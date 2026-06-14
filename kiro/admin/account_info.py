# -*- coding: utf-8 -*-
"""
Kiro account info refresher.

Wraps three Kiro REST endpoints so the admin panel can show real
subscription / quota / ban data (same data Kiro-Go shows):

    GET  {q_host}/getUsageLimits?origin=AI_EDITOR&resourceType=AGENTIC_REQUEST&isEmailRequired=true
    POST {q_host}/GetUserInfo                  body: {"origin":"KIRO_IDE"}
    POST {q_host}/ListAvailableProfiles        body: {"maxResults":10}

Results are persisted to the `account_info` table keyed by account_id.
"""

import json
import time
from dataclasses import dataclass
from typing import Any, Dict, Optional, Tuple
from urllib.parse import quote

from loguru import logger

from kiro.admin import db as admin_db
from kiro.auth import AuthType, KiroAuthManager
from kiro.http_client import KiroHttpClient


# ---------------------------------------------------------------------------
# Subscription parsing (mirrors Kiro-Go logic so tiers line up cross-tool)
# ---------------------------------------------------------------------------
def _parse_subscription_type(raw: str) -> str:
    upper = (raw or "").upper()
    if "PRO_PLUS" in upper or "PROPLUS" in upper:
        return "PRO_PLUS"
    if "POWER" in upper:
        return "POWER"
    if "PRO" in upper:
        return "PRO"
    return "FREE"


def _coerce_epoch(raw: Any) -> Optional[int]:
    """Kiro returns either int or string epochs depending on endpoint."""
    if raw is None or raw == "":
        return None
    try:
        val = int(raw)
        if val > 0:
            return val
    except (TypeError, ValueError):
        pass
    try:
        val = float(raw)
        if val > 0:
            return int(val)
    except (TypeError, ValueError):
        pass
    return None


# ---------------------------------------------------------------------------
# Result
# ---------------------------------------------------------------------------
@dataclass
class AccountInfoResult:
    ok: bool
    info: Optional[Dict[str, Any]] = None
    error: Optional[str] = None
    ban_status: str = "ACTIVE"
    ban_reason: Optional[str] = None


# ---------------------------------------------------------------------------
# Low-level REST calls
# ---------------------------------------------------------------------------
def _profile_arn_query(auth_manager: KiroAuthManager) -> str:
    arn = (auth_manager.profile_arn or "").strip()
    return f"&profileArn={quote(arn, safe='')}" if arn else ""


async def _get_usage_limits(
    auth_manager: KiroAuthManager, http_client: KiroHttpClient
) -> Dict[str, Any]:
    url = (
        f"{auth_manager.q_host}/getUsageLimits"
        "?origin=AI_EDITOR&resourceType=AGENTIC_REQUEST&isEmailRequired=true"
        + _profile_arn_query(auth_manager)
    )
    response = await http_client.request_with_retry(
        method="GET", url=url, json_data=None, params=None, stream=False
    )
    if response.status_code != 200:
        body = response.text
        raise RuntimeError(f"HTTP {response.status_code}: {body[:300]}")
    return response.json()


async def _get_user_info(
    auth_manager: KiroAuthManager, http_client: KiroHttpClient
) -> Dict[str, Any]:
    url = f"{auth_manager.q_host}/GetUserInfo"
    response = await http_client.request_with_retry(
        method="POST",
        url=url,
        json_data={"origin": "KIRO_IDE"},
        params=None,
        stream=False,
    )
    if response.status_code != 200:
        raise RuntimeError(f"HTTP {response.status_code}: {response.text[:300]}")
    return response.json()


async def _list_available_profiles(
    auth_manager: KiroAuthManager, http_client: KiroHttpClient
) -> list:
    url = f"{auth_manager.q_host}/ListAvailableProfiles"
    response = await http_client.request_with_retry(
        method="POST",
        url=url,
        json_data={"maxResults": 10},
        params=None,
        stream=False,
    )
    if response.status_code != 200:
        raise RuntimeError(f"HTTP {response.status_code}: {response.text[:300]}")
    data = response.json()
    return data.get("profiles", []) or []


# ---------------------------------------------------------------------------
# Parsing
# ---------------------------------------------------------------------------
def _parse_usage_limits(payload: Dict[str, Any]) -> Dict[str, Any]:
    info: Dict[str, Any] = {
        "usage_current": 0.0,
        "usage_limit": 0.0,
        "next_reset_date": None,
        "trial_current": 0.0,
        "trial_limit": 0.0,
        "trial_status": None,
        "trial_expires_at": None,
        "subscription_type": None,
        "subscription_title": None,
    }

    user_info = payload.get("userInfo") or {}
    info["email"] = user_info.get("email")
    info["user_id"] = user_info.get("userId")

    sub = payload.get("subscriptionInfo") or {}
    raw_label = (
        sub.get("subscriptionTitle")
        or sub.get("subscriptionName")
        or sub.get("subscriptionType")
        or ""
    )
    info["subscription_type"] = _parse_subscription_type(raw_label)
    info["subscription_title"] = sub.get("subscriptionTitle") or sub.get("subscriptionName")

    breakdown_list = payload.get("usageBreakdownList") or []
    if breakdown_list:
        breakdown = breakdown_list[0] or {}
        info["usage_current"] = float(breakdown.get("currentUsage") or 0)
        info["usage_limit"] = float(breakdown.get("usageLimit") or 0)

        trial = breakdown.get("freeTrialInfo") or {}
        info["trial_current"] = float(trial.get("currentUsage") or 0)
        info["trial_limit"] = float(trial.get("usageLimit") or 0)
        info["trial_status"] = trial.get("freeTrialStatus")
        info["trial_expires_at"] = _coerce_epoch(trial.get("freeTrialExpiry"))

    reset_raw = payload.get("nextDateReset")
    reset_epoch = _coerce_epoch(reset_raw)
    if reset_epoch:
        info["next_reset_date"] = time.strftime(
            "%Y-%m-%d", time.gmtime(reset_epoch)
        )

    return info


# ---------------------------------------------------------------------------
# Persistence
# ---------------------------------------------------------------------------
async def _upsert_account_info(account_id: str, fields: Dict[str, Any]) -> None:
    """Insert or update the account_info row for this account_id."""
    columns = [
        "email", "user_id", "subscription_type", "subscription_title",
        "usage_current", "usage_limit", "next_reset_date",
        "trial_current", "trial_limit", "trial_status", "trial_expires_at",
        "ban_status", "ban_reason", "ban_time",
        "profile_arn", "last_refresh_at", "last_refresh_error",
    ]

    values = [fields.get(c) for c in columns]

    placeholders = ", ".join(["?"] * (len(columns) + 1))
    col_sql = ", ".join(columns)
    update_sql = ", ".join(f"{c} = excluded.{c}" for c in columns)

    await admin_db.execute(
        f"INSERT INTO account_info (account_id, {col_sql}) VALUES ({placeholders}) "
        f"ON CONFLICT(account_id) DO UPDATE SET {update_sql}",
        tuple([account_id] + values),
    )


async def get_account_info(account_id: str) -> Optional[Dict[str, Any]]:
    """Fetch the persisted account_info row as a dict, or None."""
    row = await admin_db.fetch_one(
        "SELECT * FROM account_info WHERE account_id = ?", (account_id,)
    )
    if not row:
        return None
    return {k: row[k] for k in row.keys()}


async def clear_account_info(account_id: str) -> None:
    """Called on account delete (FK cascade usually covers this, defensive)."""
    await admin_db.execute(
        "DELETE FROM account_info WHERE account_id = ?", (account_id,)
    )


# ---------------------------------------------------------------------------
# High-level refresh
# ---------------------------------------------------------------------------
async def refresh_account_info(
    account_manager, account_id: str
) -> AccountInfoResult:
    """
    Pull fresh subscription / usage / profile data from Kiro and write it
    into account_info. Detects ban states (TEMPORARILY_SUSPENDED / 401 / 403)
    and flips the row's ban_status.

    account_manager: the AccountManager instance (imported at call site to
                     avoid a circular import in this module).
    """
    from kiro.account_manager import Account  # local to dodge cycles

    row = await admin_db.fetch_one(
        "SELECT id, alias, type, config_json, priority, enabled FROM accounts WHERE id = ?",
        (account_id,),
    )
    if not row:
        return AccountInfoResult(ok=False, error="Account not found")

    # Prefer the in-memory account so we reuse its initialized auth_manager.
    active = account_manager.get_account(account_id)
    if active and active.auth_manager:
        auth_manager = active.auth_manager
    else:
        # Build one ad hoc (same flow as /accounts/{id}/test).
        try:
            cfg = json.loads(row["config_json"])
        except Exception:
            return AccountInfoResult(ok=False, error="Invalid account config")
        stub = Account(
            id=row["id"],
            alias=row["alias"],
            type=row["type"],
            config=cfg,
            priority=row["priority"],
            enabled=bool(row["enabled"]),
        )
        auth_manager = account_manager._build_auth_manager(stub)
        if auth_manager is None:
            return AccountInfoResult(
                ok=False, error=f"Unsupported config for type={row['type']}"
            )
        try:
            await auth_manager.get_access_token()
        except Exception as e:
            return AccountInfoResult(ok=False, error=f"Token refresh failed: {e}")

    client = KiroHttpClient(
        auth_manager,
        shared_client=None,
        proxy_url=auth_manager.proxy_url,
    )
    try:
        try:
            usage_payload = await _get_usage_limits(auth_manager, client)
        except Exception as e:
            return await _handle_fetch_failure(account_manager, account_id, e)

        parsed = _parse_usage_limits(usage_payload)

        # Also try to discover profile_arn if we don't already have one cached
        # on the auth manager. This mirrors ResolveProfileArn() in Kiro-Go.
        detected_arn = (auth_manager.profile_arn or "").strip() or None
        if not detected_arn:
            try:
                profiles = await _list_available_profiles(auth_manager, client)
                for p in profiles:
                    arn = (p.get("arn") or "").strip()
                    if arn:
                        detected_arn = arn
                        break
            except Exception as e:
                logger.debug(f"ListAvailableProfiles failed (non-fatal): {e}")

        now = int(time.time())
        fields = {
            "email": parsed.get("email"),
            "user_id": parsed.get("user_id"),
            "subscription_type": parsed["subscription_type"],
            "subscription_title": parsed["subscription_title"],
            "usage_current": parsed["usage_current"],
            "usage_limit": parsed["usage_limit"],
            "next_reset_date": parsed["next_reset_date"],
            "trial_current": parsed["trial_current"],
            "trial_limit": parsed["trial_limit"],
            "trial_status": parsed["trial_status"],
            "trial_expires_at": parsed["trial_expires_at"],
            "ban_status": "ACTIVE",
            "ban_reason": None,
            "ban_time": None,
            "profile_arn": detected_arn,
            "last_refresh_at": now,
            "last_refresh_error": None,
        }
        await _upsert_account_info(account_id, fields)

        # Auto-adopt the real account email as the display alias when the
        # user didn't pick a meaningful one at import time. We only overwrite
        # aliases that are clearly auto-generated placeholders so custom
        # names stay. Includes the old pre-"optional alias" default names
        # (Builder ID / IdC / SSO Cookie / Kiro JSON) so existing accounts
        # get upgraded on their next refresh too.
        email = parsed.get("email")
        if email:
            try:
                current_alias = (row["alias"] or "").strip()
                AUTO_ALIASES = {
                    "", "imported", "Builder ID", "IdC",
                    "SSO Cookie", "Kiro JSON",
                }
                should_replace = (
                    current_alias in AUTO_ALIASES
                    or current_alias == account_id
                    or current_alias.startswith("imported-")
                )
                if should_replace and current_alias != email:
                    await account_manager.update_account(account_id, alias=email)
            except Exception as e:
                logger.debug(f"Alias auto-sync for {account_id} failed: {e}")

        logger.info(
            f"Refreshed account_info for {account_id} "
            f"(tier={parsed['subscription_type']}, "
            f"usage={parsed['usage_current']}/{parsed['usage_limit']})"
        )
        return AccountInfoResult(ok=True, info=fields)
    finally:
        await client.close()


async def _handle_fetch_failure(
    account_manager, account_id: str, exc: Exception
) -> AccountInfoResult:
    """
    Classify the error and record it in account_info.

    TEMPORARILY_SUSPENDED  -> ban_status=BANNED  (AWS account banned)
    401 / 403              -> ban_status=BANNED  (auth broken; manual action needed)
    anything else          -> keep ban_status, just record last_refresh_error

    When a ban is detected we route the disable through account_manager.update_account
    so the in-memory pool drops this account immediately - otherwise the row is marked
    disabled in SQLite but the live request router keeps picking it until restart.
    """
    msg = str(exc)
    lower = msg.lower()
    now = int(time.time())

    if "TEMPORARILY_SUSPENDED" in msg:
        ban_status = "BANNED"
        ban_reason = "AWS temporarily suspended - unusual activity detected"
    elif "http 401" in lower or "http 403" in lower or "expired" in lower or "invalid_grant" in lower:
        ban_status = "BANNED"
        ban_reason = "Authentication failed - token invalid or expired"
    else:
        ban_status = "ACTIVE"
        ban_reason = None

    if ban_status == "BANNED":
        try:
            await account_manager.update_account(account_id, enabled=False)
        except Exception as e:
            # Fallback to raw SQL if manager update fails, so we at least
            # mark it disabled in the DB even if memory sync didn't happen.
            logger.warning(
                f"update_account(enabled=False) failed for {account_id}: {e}; "
                "falling back to raw UPDATE"
            )
            await admin_db.execute(
                "UPDATE accounts SET enabled = 0 WHERE id = ?", (account_id,)
            )

    fields = {
        "email": None,
        "user_id": None,
        "subscription_type": None,
        "subscription_title": None,
        "usage_current": 0,
        "usage_limit": 0,
        "next_reset_date": None,
        "trial_current": 0,
        "trial_limit": 0,
        "trial_status": None,
        "trial_expires_at": None,
        "ban_status": ban_status,
        "ban_reason": ban_reason,
        "ban_time": now if ban_status == "BANNED" else None,
        "profile_arn": None,
        "last_refresh_at": now,
        "last_refresh_error": msg[:500],
    }
    # Preserve fields we may already know (don't overwrite good data with nulls
    # for non-ban errors). Only overwrite the control columns.
    existing = await get_account_info(account_id)
    if existing and ban_status == "ACTIVE":
        for keep in (
            "email", "user_id", "subscription_type", "subscription_title",
            "usage_current", "usage_limit", "next_reset_date",
            "trial_current", "trial_limit", "trial_status", "trial_expires_at",
            "profile_arn",
        ):
            fields[keep] = existing.get(keep) or fields[keep]

    await _upsert_account_info(account_id, fields)
    logger.warning(
        f"refresh_account_info({account_id}) failed: {msg[:200]}  [ban={ban_status}]"
    )
    return AccountInfoResult(
        ok=False, error=msg, ban_status=ban_status, ban_reason=ban_reason
    )
