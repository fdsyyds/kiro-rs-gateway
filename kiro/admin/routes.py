# -*- coding: utf-8 -*-
"""
Admin API routes.

Mounted at /admin/api/*. Session-cookie authenticated. Endpoints:
  POST /login
  POST /logout
  POST /change-password
  GET  /me
  GET  /accounts
  POST /accounts
  PUT  /accounts/{id}
  DELETE /accounts/{id}
  POST /accounts/{id}/test
  POST /accounts/{id}/reset
  GET  /accounts/{id}/stats
  GET  /dashboard
  GET  /logs
  GET  /settings
  PUT  /settings
"""

import asyncio
import json
import time
from typing import Any, Dict, List, Optional

from fastapi import (
    APIRouter,
    Cookie,
    Depends,
    HTTPException,
    Query,
    Request,
    Response,
    status,
)
from pydantic import BaseModel, Field
from loguru import logger

from kiro.admin import auth, db, stats, account_info as info_mod, auth_flows, keys_cache, account_meta_cache
from kiro.admin.auth import (
    SESSION_COOKIE_NAME,
    authenticate,
    change_password,
    clear_session_cookie,
    create_session,
    destroy_session,
    lookup_session,
    set_session_cookie,
)
from kiro.admin.settings_cache import invalidate_cache as invalidate_settings_cache, resolve_proxy_url
from kiro.account_errors import ErrorType
from kiro.http_client import KiroHttpClient
from kiro.auth import AuthType
from kiro.config import VPN_PROXY_URL


router = APIRouter(prefix="/admin/api", tags=["admin"])


SESSION_TTL_SECONDS = 7 * 24 * 3600  # 7 days


# ---------------------------------------------------------------------------
# Dependencies
# ---------------------------------------------------------------------------

async def get_session(
    request: Request,
    session_cookie: Optional[str] = Cookie(None, alias=SESSION_COOKIE_NAME),
) -> dict:
    if not session_cookie:
        raise HTTPException(401, "Not authenticated")
    sess = await lookup_session(session_cookie)
    if not sess:
        raise HTTPException(401, "Session expired")
    return sess


async def require_active_session(session: dict = Depends(get_session)) -> dict:
    """Session valid AND password already changed."""
    if session.get("must_change_password"):
        raise HTTPException(403, "Password change required")
    return session


def get_account_manager(request: Request):
    manager = getattr(request.app.state, "account_manager", None)
    if manager is None:
        raise HTTPException(503, "Account manager not initialized")
    return manager


# ---------------------------------------------------------------------------
# Request / response models
# ---------------------------------------------------------------------------

class LoginRequest(BaseModel):
    username: str
    password: str


class ChangePasswordRequest(BaseModel):
    current_password: str
    new_password: str = Field(min_length=6)


class AccountCreate(BaseModel):
    alias: str
    type: str = Field(pattern="^(json|sqlite|refresh_token)$")
    config: Dict[str, Any]
    priority: int = 100
    weight: int = 1
    enabled: bool = True


class AccountUpdate(BaseModel):
    alias: Optional[str] = None
    config: Optional[Dict[str, Any]] = None
    priority: Optional[int] = None
    weight: Optional[int] = None
    enabled: Optional[bool] = None


class SettingsUpdate(BaseModel):
    settings: Dict[str, str]


# --- import flow payloads ------------------------------------------------

class BuilderIdStart(BaseModel):
    region: str = "us-east-1"


class IamSsoStart(BaseModel):
    start_url: str
    region: str = "us-east-1"


class IamSsoComplete(BaseModel):
    session_id: str
    callback_url: str
    alias: str
    priority: int = 100
    weight: int = 1
    proxy_url: str = ""


class BuilderIdComplete(BaseModel):
    """Finalize a builder-id login: take the account_config from the last
    successful poll result and persist it as an account row."""
    alias: str
    account_config: Dict[str, Any]
    priority: int = 100
    weight: int = 1
    proxy_url: str = ""


class SsoTokenImport(BaseModel):
    bearer_token: str
    alias: str
    region: str = "us-east-1"
    start_url: str = "https://view.awsapps.com/start"
    priority: int = 100
    weight: int = 1
    proxy_url: str = ""


class KiroLocalImport(BaseModel):
    alias: str
    payload: Dict[str, Any]
    priority: int = 100
    weight: int = 1
    proxy_url: str = ""


class CredentialsBatchImport(BaseModel):
    payload: Any  # dict / list / {"accounts":[...]}


# --- proxy users / api keys ---------------------------------------------

class ProxyUserCreate(BaseModel):
    name: str = Field(min_length=1, max_length=64)
    notes: Optional[str] = None


class ProxyUserUpdate(BaseModel):
    name: Optional[str] = Field(default=None, min_length=1, max_length=64)
    notes: Optional[str] = None
    enabled: Optional[bool] = None


class ProxyKeyCreate(BaseModel):
    label: Optional[str] = None


class ProxyKeyUpdate(BaseModel):
    label: Optional[str] = None
    enabled: Optional[bool] = None


# ---------------------------------------------------------------------------
# Auth endpoints
# ---------------------------------------------------------------------------

@router.post("/login")
async def login(payload: LoginRequest, response: Response):
    user = await authenticate(payload.username, payload.password)
    if not user:
        raise HTTPException(401, "Invalid credentials")

    token, expires_at = await create_session(user["id"], SESSION_TTL_SECONDS)
    set_session_cookie(response, token, SESSION_TTL_SECONDS)

    return {
        "username": user["username"],
        "must_change_password": user["must_change_password"],
        "expires_at": expires_at,
    }


@router.post("/logout")
async def logout(
    response: Response,
    session_cookie: Optional[str] = Cookie(None, alias=SESSION_COOKIE_NAME),
):
    if session_cookie:
        await destroy_session(session_cookie)
    clear_session_cookie(response)
    return {"ok": True}


@router.get("/me")
async def me(session: dict = Depends(get_session)):
    return {
        "username": session["username"],
        "must_change_password": session["must_change_password"],
    }


@router.post("/change-password")
async def change_password_endpoint(
    payload: ChangePasswordRequest,
    session: dict = Depends(get_session),
):
    user = await authenticate(session["username"], payload.current_password)
    if not user:
        raise HTTPException(400, "Current password is incorrect")

    await change_password(session["user_id"], payload.new_password)
    return {"ok": True}


# ---------------------------------------------------------------------------
# Account endpoints
# ---------------------------------------------------------------------------

def _account_health(account) -> Dict[str, Any]:
    """Compute human-readable health info for an in-memory Account."""
    from kiro.config import (
        ACCOUNT_RECOVERY_TIMEOUT,
        ACCOUNT_MAX_BACKOFF_MULTIPLIER,
    )

    now = time.time()
    max_failures = account.failures
    last_failure_time = account.last_failure_time

    if max_failures == 0:
        status_label = "healthy"
        cooldown_until = None
    else:
        backoff_multiplier = min(
            2 ** (max_failures - 1), ACCOUNT_MAX_BACKOFF_MULTIPLIER
        )
        effective_timeout = ACCOUNT_RECOVERY_TIMEOUT * backoff_multiplier
        cooldown_until = int(last_failure_time + effective_timeout)
        if now >= cooldown_until:
            status_label = "recovering"
        elif max_failures >= 5:
            status_label = "broken"
        else:
            status_label = "cooldown"

    model_cooldowns_info = {}
    for model_name, mc in account.model_cooldowns.items():
        if mc.failures > 0:
            bm = min(2 ** (mc.failures - 1), ACCOUNT_MAX_BACKOFF_MULTIPLIER)
            et = ACCOUNT_RECOVERY_TIMEOUT * bm
            model_cooldowns_info[model_name] = {
                "failures": mc.failures,
                "cooldown_until": int(mc.last_failure_time + et),
            }

    return {
        "status": status_label,
        "failures": max_failures,
        "last_failure_time": int(last_failure_time) if last_failure_time else None,
        "cooldown_until": cooldown_until,
        "model_cooldowns": model_cooldowns_info if model_cooldowns_info else None,
        "last_error_at": account.last_error_at,
        "last_error_code": account.last_error_code,
        "last_error_reason": account.last_error_reason,
        "token_expires_at": account.token_expires_at,
    }


async def _account_to_dict(account, include_stats: bool = True) -> Dict[str, Any]:
    # Strip sensitive fields from config before sending to client
    sanitized_config = dict(account.config)
    if "refresh_token" in sanitized_config:
        tok = sanitized_config["refresh_token"]
        sanitized_config["refresh_token"] = (
            f"{tok[:6]}...{tok[-4:]}" if isinstance(tok, str) and len(tok) > 12 else "***"
        )

    data: Dict[str, Any] = {
        "id": account.id,
        "alias": account.alias,
        "type": account.type,
        "config": sanitized_config,
        "priority": account.priority,
        "weight": getattr(account, "weight", 1),
        "enabled": account.enabled,
        "models_cached_at": int(account.models_cached_at) if account.models_cached_at else None,
        "available_models": (
            account.model_resolver.get_available_models()
            if account.model_resolver
            else []
        ),
        "health": _account_health(account),
    }

    if include_stats:
        data["stats"] = {
            "total_requests": account.stats.total_requests,
            "successful_requests": account.stats.successful_requests,
            "failed_requests": account.stats.failed_requests,
        }
        data["usage"] = await stats.account_usage_summary(account.id)
        data["info"] = await info_mod.get_account_info(account.id)

    return data


@router.get("/accounts")
async def list_accounts(
    request: Request,
    _: dict = Depends(require_active_session),
):
    manager = get_account_manager(request)

    # Also include disabled accounts from DB so user can re-enable them.
    rows = await db.fetch_all(
        "SELECT id, alias, type, config_json, priority, weight, enabled "
        "FROM accounts ORDER BY priority ASC, created_at ASC"
    )

    items: List[Dict[str, Any]] = []
    for row in rows:
        in_mem = manager.get_account(row["id"])
        if in_mem:
            items.append(await _account_to_dict(in_mem))
        else:
            # Disabled: build a slim representation
            import json as _json
            try:
                cfg = _json.loads(row["config_json"])
            except Exception:
                cfg = {}
            if "refresh_token" in cfg:
                tok = cfg["refresh_token"]
                cfg["refresh_token"] = (
                    f"{tok[:6]}...{tok[-4:]}" if isinstance(tok, str) and len(tok) > 12 else "***"
                )
            items.append({
                "id": row["id"],
                "alias": row["alias"],
                "type": row["type"],
                "config": cfg,
                "priority": row["priority"],
                "weight": max(1, int(row["weight"] or 1)),
                "enabled": bool(row["enabled"]),
                "available_models": [],
                "health": {"status": "disabled"},
                "stats": {"total_requests": 0, "successful_requests": 0, "failed_requests": 0},
                "usage": {
                    "today_success": 0, "today_failure": 0,
                    "month_success": 0, "month_failure": 0,
                    "avg_latency_ms": 0, "top_models": [],
                },
                "info": await info_mod.get_account_info(row["id"]),
            })
    return {"items": items, "count": len(items)}


@router.post("/accounts")
async def create_account(
    payload: AccountCreate,
    request: Request,
    _: dict = Depends(require_active_session),
):
    _validate_account_config(payload.type, payload.config)

    manager = get_account_manager(request)
    account = await manager.add_account(
        alias=payload.alias,
        type=payload.type,
        config=payload.config,
        priority=payload.priority,
        weight=payload.weight,
        enabled=payload.enabled,
    )

    # Fire-and-forget: pull real subscription/quota/email from Kiro so the
    # account card has data within a few seconds of being added. Failures are
    # logged but don't block the response.
    if payload.enabled:
        asyncio.create_task(_safe_refresh_info(manager, account.id))

    await account_meta_cache.reload()
    return await _account_to_dict(account)


async def _safe_refresh_info(manager, account_id: str) -> None:
    try:
        await info_mod.refresh_account_info(manager, account_id)
    except Exception as e:
        logger.debug(f"Background refresh_account_info failed for {account_id}: {e}")
    # Email may have changed (e.g. first time we learned it from Kiro).
    try:
        await account_meta_cache.reload()
    except Exception as e:
        logger.debug(f"account_meta_cache reload failed: {e}")


@router.put("/accounts/{account_id}")
async def update_account(
    account_id: str,
    payload: AccountUpdate,
    request: Request,
    _: dict = Depends(require_active_session),
):
    if payload.config is not None:
        row = await db.fetch_one(
            "SELECT type, config_json FROM accounts WHERE id = ?", (account_id,)
        )
        if not row:
            raise HTTPException(404, "Account not found")

        # For refresh_token accounts the UI shows the token masked
        # ("abc...xyz") and strips that mask client-side before sending.
        # If the user didn't type a new token, the resulting config has
        # no refresh_token field — which would (a) fail validation here
        # and (b) wipe the real token when manager.update_account
        # overwrites config_json. Restore the stored token so the
        # update is purely additive on the other fields.
        if row["type"] == "refresh_token" and not payload.config.get("refresh_token"):
            try:
                existing = json.loads(row["config_json"]) if row["config_json"] else {}
            except (json.JSONDecodeError, TypeError):
                existing = {}
            if existing.get("refresh_token"):
                payload.config["refresh_token"] = existing["refresh_token"]

        _validate_account_config(row["type"], payload.config)

    manager = get_account_manager(request)
    await manager.update_account(
        account_id=account_id,
        alias=payload.alias,
        config=payload.config,
        priority=payload.priority,
        weight=payload.weight,
        enabled=payload.enabled,
    )

    in_mem = manager.get_account(account_id)
    if in_mem:
        await account_meta_cache.reload()
        return await _account_to_dict(in_mem)

    row = await db.fetch_one(
        "SELECT id, alias, type, priority, weight, enabled FROM accounts WHERE id = ?",
        (account_id,),
    )
    if not row:
        raise HTTPException(404, "Account not found")
    await account_meta_cache.reload()
    return {
        "id": row["id"],
        "alias": row["alias"],
        "type": row["type"],
        "priority": row["priority"],
        "weight": max(1, int(row["weight"] or 1)),
        "enabled": bool(row["enabled"]),
    }


@router.delete("/accounts/{account_id}")
async def delete_account(
    account_id: str,
    request: Request,
    _: dict = Depends(require_active_session),
):
    manager = get_account_manager(request)
    await manager.remove_account(account_id)
    await account_meta_cache.reload()
    return {"ok": True}


@router.post("/accounts/{account_id}/test")
async def test_account(
    account_id: str,
    request: Request,
    _: dict = Depends(require_active_session),
):
    """Live test: refresh token + call ListAvailableModels."""
    manager = get_account_manager(request)
    account = manager.get_account(account_id)

    if account is None:
        # Account is disabled or not in memory; try to build one ad hoc from DB row.
        row = await db.fetch_one(
            "SELECT id, alias, type, config_json, priority, enabled "
            "FROM accounts WHERE id = ?",
            (account_id,),
        )
        if not row:
            raise HTTPException(404, "Account not found")
        import json as _json
        from kiro.account_manager import Account as _Account
        try:
            cfg = _json.loads(row["config_json"])
        except Exception:
            raise HTTPException(400, "Invalid account config")
        account = _Account(
            id=row["id"],
            alias=row["alias"],
            type=row["type"],
            config=cfg,
            priority=row["priority"],
            enabled=bool(row["enabled"]),
        )

    auth_manager = manager._build_auth_manager(account)
    if auth_manager is None:
        return {
            "ok": False,
            "stage": "build_auth",
            "error": f"Unsupported or invalid config for type={account.type}",
        }

    started = time.time()
    try:
        token = await auth_manager.get_access_token()
    except Exception as e:
        return {"ok": False, "stage": "refresh_token", "error": str(e)}

    token_expires_at = None
    try:
        if auth_manager._expires_at:
            token_expires_at = int(auth_manager._expires_at.timestamp())
    except Exception:
        pass

    params = {"origin": "AI_EDITOR"}
    if auth_manager.auth_type == AuthType.KIRO_DESKTOP and auth_manager.profile_arn:
        params["profileArn"] = auth_manager.profile_arn
    list_models_url = f"{auth_manager.q_host}/ListAvailableModels"

    proxy_url = resolve_proxy_url(account.config.get("proxy_url", ""), VPN_PROXY_URL) or None
    client = KiroHttpClient(auth_manager, shared_client=None, proxy_url=proxy_url)
    try:
        response = await client.request_with_retry(
            method="GET",
            url=list_models_url,
            json_data=None,
            params=params,
            stream=False,
        )
        if response.status_code != 200:
            return {
                "ok": False,
                "stage": "list_models",
                "status_code": response.status_code,
                "latency_ms": int((time.time() - started) * 1000),
            }
        data = response.json()
        models = [m.get("modelId") for m in data.get("models", []) if m.get("modelId")]
    except Exception as e:
        return {
            "ok": False,
            "stage": "list_models",
            "error": str(e),
            "latency_ms": int((time.time() - started) * 1000),
        }
    finally:
        await client.close()

    return {
        "ok": True,
        "token_expires_at": token_expires_at,
        "region": auth_manager._region,
        "api_region": getattr(auth_manager, "_detected_api_region", None),
        "auth_type": auth_manager.auth_type.value,
        "models": models,
        "model_count": len(models),
        "latency_ms": int((time.time() - started) * 1000),
    }


@router.post("/accounts/{account_id}/reset")
async def reset_account(
    account_id: str,
    request: Request,
    _: dict = Depends(require_active_session),
):
    manager = get_account_manager(request)
    await manager.reset_account(account_id)
    return {"ok": True}


@router.post("/accounts/{account_id}/refresh-info")
async def refresh_account_info_endpoint(
    account_id: str,
    request: Request,
    _: dict = Depends(require_active_session),
):
    """
    Pull fresh subscription / quota / email / profile ARN data from Kiro
    and persist it to account_info. This is the same data Kiro-Go shows on
    its account cards (sub tier, credits, trial, ban status, ...).
    """
    manager = get_account_manager(request)
    result = await info_mod.refresh_account_info(manager, account_id)
    info = await info_mod.get_account_info(account_id)
    return {
        "ok": result.ok,
        "error": result.error,
        "ban_status": result.ban_status,
        "ban_reason": result.ban_reason,
        "info": info,
    }


@router.get("/accounts/{account_id}/stats")
async def account_stats(
    account_id: str,
    days: int = Query(7, ge=1, le=90),
    _: dict = Depends(require_active_session),
):
    return {
        "summary": await stats.account_usage_summary(account_id),
        "trend": await stats.account_daily_trend(account_id, days),
        "models": await stats.account_model_distribution(account_id, days),
    }


def _validate_account_config(type_: str, config: Dict[str, Any]) -> None:
    """Ensure the config dict has the required fields for the given type."""
    if type_ in ("json", "sqlite"):
        if not config.get("path"):
            raise HTTPException(400, f"type={type_} requires 'path' in config")
    elif type_ == "refresh_token":
        if not config.get("refresh_token"):
            raise HTTPException(400, "type=refresh_token requires 'refresh_token' in config")
    else:
        raise HTTPException(400, f"Unknown account type: {type_}")


# ---------------------------------------------------------------------------
# Dashboard / logs
# ---------------------------------------------------------------------------

@router.get("/dashboard")
async def dashboard(
    request: Request,
    _: dict = Depends(require_active_session),
):
    manager = get_account_manager(request)
    summary = await stats.dashboard_summary()
    trend = await stats.global_daily_trend(7)
    recent = await stats.recent_logs(10)

    account_snapshots = []
    for acc in manager.list_accounts():
        account_snapshots.append({
            "id": acc.id,
            "alias": acc.alias,
            "type": acc.type,
            "health": _account_health(acc),
            "stats": {
                "total_requests": acc.stats.total_requests,
                "successful_requests": acc.stats.successful_requests,
                "failed_requests": acc.stats.failed_requests,
            },
        })

    return {
        "summary": summary,
        "trend": trend,
        "recent_logs": recent,
        "accounts": account_snapshots,
    }


@router.get("/logs")
async def list_logs(
    page: int = Query(1, ge=1),
    page_size: int = Query(50, ge=1, le=200),
    account_id: Optional[str] = None,
    model: Optional[str] = None,
    status_filter: Optional[str] = Query(None, alias="status"),
    user_id: Optional[int] = None,
    _: dict = Depends(require_active_session),
):
    return await stats.search_logs(
        page, page_size, account_id, model, status_filter, user_id
    )


# ---------------------------------------------------------------------------
# Settings
# ---------------------------------------------------------------------------

# Allowed settings keys — whitelist to avoid arbitrary writes.
ALLOWED_SETTING_KEYS = {
    "vpn_proxy_url",
    "log_retention_days",
    "fake_reasoning_handling",
}


@router.get("/settings")
async def get_settings(_: dict = Depends(require_active_session)):
    values = await db.get_all_settings()
    # Only return whitelisted keys.
    return {k: values.get(k, "") for k in ALLOWED_SETTING_KEYS}


@router.put("/settings")
async def update_settings(
    payload: SettingsUpdate,
    _: dict = Depends(require_active_session),
):
    unknown = set(payload.settings.keys()) - ALLOWED_SETTING_KEYS
    if unknown:
        raise HTTPException(400, f"Unknown settings keys: {', '.join(unknown)}")

    for k, v in payload.settings.items():
        # An explicit empty string means "unset" - drop the row so the caller
        # falls back to the .env default. Without this, clearing an input on
        # the UI would be a no-op because the DB still held the old value.
        if v is None or v == "":
            await db.delete_setting(k)
        else:
            await db.set_setting(k, v)

    # Drop the proxy_api_key TTL cache and re-pull every override so the next
    # request picks up the new fake_reasoning / log_retention values immediately.
    invalidate_settings_cache()
    from kiro.admin import settings_cache
    await settings_cache.reload_from_db()

    return {"ok": True, "count": len(payload.settings)}


# ---------------------------------------------------------------------------
# Account import flows (Builder ID / IdC / SSO Token / JSON)
# ---------------------------------------------------------------------------

async def _persist_imported_account(
    request: Request,
    alias: str,
    config: Dict[str, Any],
    priority: int = 100,
    weight: int = 1,
    proxy_url: str = "",
) -> Dict[str, Any]:
    """Create a refresh_token account from an imported config and kick off
    a background account_info refresh.

    An empty alias is stored as "imported-<short-id>" so the follow-up
    refresh_account_info() can detect it and replace it with the real email.
    """
    if proxy_url:
        config["proxy_url"] = proxy_url
    manager = get_account_manager(request)
    # Empty alias -> placeholder; gets replaced with email after first refresh.
    effective_alias = (alias or "").strip() or "imported"
    account = await manager.add_account(
        alias=effective_alias,
        type="refresh_token",
        config=config,
        priority=priority,
        weight=weight,
        enabled=True,
    )
    asyncio.create_task(_safe_refresh_info(manager, account.id))
    return await _account_to_dict(account)


@router.post("/auth/builder-id/start")
async def auth_builder_id_start(
    payload: BuilderIdStart,
    _: dict = Depends(require_active_session),
):
    try:
        return await auth_flows.start_builder_id_login(region=payload.region)
    except Exception as e:
        logger.exception("builder-id start failed")
        raise HTTPException(400, f"Builder ID login start failed: {e}")


@router.get("/auth/builder-id/poll/{session_id}")
async def auth_builder_id_poll(
    session_id: str,
    _: dict = Depends(require_active_session),
):
    try:
        return await auth_flows.poll_builder_id_auth(session_id)
    except Exception as e:
        logger.exception("builder-id poll failed")
        raise HTTPException(400, f"Builder ID poll failed: {e}")


@router.post("/auth/builder-id/complete")
async def auth_builder_id_complete(
    payload: BuilderIdComplete,
    request: Request,
    _: dict = Depends(require_active_session),
):
    if not payload.account_config.get("refresh_token"):
        raise HTTPException(400, "account_config missing refresh_token")
    return await _persist_imported_account(
        request, payload.alias, payload.account_config, payload.priority, payload.weight, payload.proxy_url
    )


@router.post("/auth/iam-sso/start")
async def auth_iam_sso_start(
    payload: IamSsoStart,
    _: dict = Depends(require_active_session),
):
    try:
        return await auth_flows.start_iam_sso_login(
            start_url=payload.start_url, region=payload.region
        )
    except Exception as e:
        logger.exception("iam-sso start failed")
        raise HTTPException(400, f"IAM SSO login start failed: {e}")


@router.post("/auth/iam-sso/complete")
async def auth_iam_sso_complete(
    payload: IamSsoComplete,
    request: Request,
    _: dict = Depends(require_active_session),
):
    try:
        config = await auth_flows.complete_iam_sso_login(
            session_id=payload.session_id, callback_url=payload.callback_url
        )
    except Exception as e:
        raise HTTPException(400, f"IAM SSO complete failed: {e}")
    return await _persist_imported_account(
        request, payload.alias, config, payload.priority, payload.weight, payload.proxy_url
    )


@router.post("/auth/sso-token/import")
async def auth_sso_token_import(
    payload: SsoTokenImport,
    request: Request,
    _: dict = Depends(require_active_session),
):
    try:
        config = await auth_flows.import_sso_token(
            bearer_token=payload.bearer_token,
            region=payload.region,
            start_url=payload.start_url,
        )
    except Exception as e:
        logger.exception("sso-token import failed")
        raise HTTPException(400, f"SSO Token import failed: {e}")
    return await _persist_imported_account(
        request, payload.alias, config, payload.priority, payload.weight, payload.proxy_url
    )


@router.post("/auth/kiro-local/import")
async def auth_kiro_local_import(
    payload: KiroLocalImport,
    request: Request,
    _: dict = Depends(require_active_session),
):
    try:
        config = auth_flows.import_kiro_local_json(payload.payload)
    except ValueError as e:
        raise HTTPException(400, str(e))
    return await _persist_imported_account(
        request, payload.alias, config, payload.priority, payload.weight, payload.proxy_url
    )


@router.post("/auth/credentials/import")
async def auth_credentials_import(
    payload: CredentialsBatchImport,
    request: Request,
    _: dict = Depends(require_active_session),
):
    try:
        entries = auth_flows.import_credentials_json(payload.payload)
    except ValueError as e:
        raise HTTPException(400, str(e))

    manager = get_account_manager(request)
    created: List[Dict[str, Any]] = []
    skipped: List[Dict[str, Any]] = []

    for entry in entries:
        try:
            account = await manager.add_account(
                alias=entry["alias"],
                type="refresh_token",
                config=entry["config"],
                priority=entry.get("priority", 100),
                weight=entry.get("weight", 1),
                enabled=entry.get("enabled", True),
            )
            if entry.get("enabled", True):
                asyncio.create_task(_safe_refresh_info(manager, account.id))
            created.append({"id": account.id, "alias": account.alias})
        except Exception as e:
            logger.warning(f"credentials batch: failed to add {entry.get('alias')}: {e}")
            skipped.append({"alias": entry.get("alias"), "error": str(e)})

    return {"ok": True, "created": created, "skipped": skipped, "total": len(entries)}


# ---------------------------------------------------------------------------
# Proxy users + API keys
# ---------------------------------------------------------------------------

async def _serialize_user_row(row) -> Dict[str, Any]:
    """Look up a user's keys and aggregate stats. Cheap (small tables)."""
    keys = await db.fetch_all(
        "SELECT id, api_key, label, enabled, last_used_at, created_at "
        "FROM proxy_api_keys WHERE user_id = ? ORDER BY id",
        (row["id"],),
    )

    total_row = await db.fetch_one(
        "SELECT COUNT(*) AS total, COALESCE(SUM(tokens),0) AS tokens, "
        "MAX(ts) AS last_ts "
        "FROM request_logs WHERE user_id = ?",
        (row["id"],),
    )
    today_start = stats.today_start_ts()
    today_row = await db.fetch_one(
        "SELECT COUNT(*) AS total, COALESCE(SUM(tokens),0) AS tokens "
        "FROM request_logs WHERE user_id = ? AND ts >= ?",
        (row["id"], today_start),
    )

    return {
        "id": row["id"],
        "name": row["name"],
        "notes": row["notes"],
        "enabled": bool(row["enabled"]),
        "created_at": row["created_at"],
        "updated_at": row["updated_at"],
        "keys": [
            {
                "id": k["id"],
                "api_key": k["api_key"],
                "label": k["label"],
                "enabled": bool(k["enabled"]),
                "last_used_at": k["last_used_at"],
                "created_at": k["created_at"],
            }
            for k in keys
        ],
        "stats": {
            "total_requests": total_row["total"] if total_row else 0,
            "total_tokens": total_row["tokens"] if total_row else 0,
            "last_used_at": total_row["last_ts"] if total_row else None,
            "today_requests": today_row["total"] if today_row else 0,
            "today_tokens": today_row["tokens"] if today_row else 0,
        },
    }


@router.get("/users")
async def list_users(_: dict = Depends(require_active_session)):
    rows = await db.fetch_all(
        "SELECT id, name, notes, enabled, created_at, updated_at "
        "FROM proxy_users ORDER BY id"
    )
    return {"items": [await _serialize_user_row(r) for r in rows]}


@router.post("/users")
async def create_user(
    payload: ProxyUserCreate,
    _: dict = Depends(require_active_session),
):
    name = payload.name.strip()
    if not name:
        raise HTTPException(400, "name must not be empty")

    now = int(time.time())
    try:
        async with db.connection() as conn:
            cursor = await conn.execute(
                "INSERT INTO proxy_users (name, notes, enabled, created_at, updated_at) "
                "VALUES (?, ?, 1, ?, ?)",
                (name, payload.notes, now, now),
            )
            user_id = cursor.lastrowid
            api_key = await _generate_unique_key(conn)
            await conn.execute(
                "INSERT INTO proxy_api_keys (user_id, api_key, label, enabled, created_at) "
                "VALUES (?, ?, ?, 1, ?)",
                (user_id, api_key, "default", now),
            )
            await conn.commit()
    except Exception as e:
        msg = str(e).lower()
        if "unique" in msg and "name" in msg:
            raise HTTPException(400, f"name already exists: {name}")
        logger.exception("create_user failed")
        raise HTTPException(500, f"create_user failed: {e}")

    await keys_cache.reload()
    row = await db.fetch_one(
        "SELECT id, name, notes, enabled, created_at, updated_at "
        "FROM proxy_users WHERE id = ?",
        (user_id,),
    )
    return await _serialize_user_row(row)


async def _generate_unique_key(conn) -> str:
    """Generate a fresh key, retry up to 3 times on the rare collision."""
    for _ in range(3):
        candidate = keys_cache.generate_api_key()
        async with conn.execute(
            "SELECT 1 FROM proxy_api_keys WHERE api_key = ? LIMIT 1",
            (candidate,),
        ) as cur:
            existing = await cur.fetchone()
        if not existing:
            return candidate
    raise HTTPException(500, "Failed to generate a unique api key")


@router.get("/users/{user_id}")
async def get_user_detail(
    user_id: int,
    _: dict = Depends(require_active_session),
):
    row = await db.fetch_one(
        "SELECT id, name, notes, enabled, created_at, updated_at "
        "FROM proxy_users WHERE id = ?",
        (user_id,),
    )
    if not row:
        raise HTTPException(404, "user not found")
    return await _serialize_user_row(row)


@router.put("/users/{user_id}")
async def update_user(
    user_id: int,
    payload: ProxyUserUpdate,
    _: dict = Depends(require_active_session),
):
    fields: List[str] = []
    params: List[Any] = []
    if payload.name is not None:
        fields.append("name = ?")
        params.append(payload.name.strip())
    if payload.notes is not None:
        fields.append("notes = ?")
        params.append(payload.notes)
    if payload.enabled is not None:
        fields.append("enabled = ?")
        params.append(1 if payload.enabled else 0)

    if not fields:
        raise HTTPException(400, "no fields to update")

    fields.append("updated_at = ?")
    params.append(int(time.time()))
    params.append(user_id)

    try:
        await db.execute(
            f"UPDATE proxy_users SET {', '.join(fields)} WHERE id = ?",
            tuple(params),
        )
    except Exception as e:
        msg = str(e).lower()
        if "unique" in msg and "name" in msg:
            raise HTTPException(400, "name already exists")
        raise

    await keys_cache.reload()
    return await get_user_detail(user_id)


@router.delete("/users/{user_id}")
async def delete_user(
    user_id: int,
    _: dict = Depends(require_active_session),
):
    async with db.connection() as conn:
        # Detach historical request_logs so we don't lose them on cascade.
        await conn.execute(
            "UPDATE request_logs SET user_id = NULL WHERE user_id = ?",
            (user_id,),
        )
        cursor = await conn.execute(
            "DELETE FROM proxy_users WHERE id = ?", (user_id,)
        )
        await conn.commit()
        if cursor.rowcount == 0:
            raise HTTPException(404, "user not found")

    await keys_cache.reload()
    return {"ok": True}


@router.post("/users/{user_id}/keys")
async def create_key(
    user_id: int,
    payload: ProxyKeyCreate,
    _: dict = Depends(require_active_session),
):
    user = await db.fetch_one("SELECT id FROM proxy_users WHERE id = ?", (user_id,))
    if not user:
        raise HTTPException(404, "user not found")

    now = int(time.time())
    async with db.connection() as conn:
        api_key = await _generate_unique_key(conn)
        cursor = await conn.execute(
            "INSERT INTO proxy_api_keys (user_id, api_key, label, enabled, created_at) "
            "VALUES (?, ?, ?, 1, ?)",
            (user_id, api_key, payload.label, now),
        )
        key_id = cursor.lastrowid
        await conn.commit()

    await keys_cache.reload()
    return {
        "id": key_id,
        "api_key": api_key,
        "label": payload.label,
        "enabled": True,
        "created_at": now,
    }


@router.put("/keys/{key_id}")
async def update_key(
    key_id: int,
    payload: ProxyKeyUpdate,
    _: dict = Depends(require_active_session),
):
    fields: List[str] = []
    params: List[Any] = []
    if payload.label is not None:
        fields.append("label = ?")
        params.append(payload.label)
    if payload.enabled is not None:
        fields.append("enabled = ?")
        params.append(1 if payload.enabled else 0)

    if not fields:
        raise HTTPException(400, "no fields to update")

    params.append(key_id)
    await db.execute(
        f"UPDATE proxy_api_keys SET {', '.join(fields)} WHERE id = ?",
        tuple(params),
    )
    await keys_cache.reload()
    return {"ok": True}


@router.delete("/keys/{key_id}")
async def delete_key(
    key_id: int,
    _: dict = Depends(require_active_session),
):
    async with db.connection() as conn:
        cursor = await conn.execute(
            "DELETE FROM proxy_api_keys WHERE id = ?", (key_id,)
        )
        await conn.commit()
        if cursor.rowcount == 0:
            raise HTTPException(404, "key not found")

    await keys_cache.reload()
    return {"ok": True}


@router.post("/keys/{key_id}/regenerate")
async def regenerate_key(
    key_id: int,
    _: dict = Depends(require_active_session),
):
    async with db.connection() as conn:
        async with conn.execute(
            "SELECT id FROM proxy_api_keys WHERE id = ?", (key_id,)
        ) as cursor:
            row = await cursor.fetchone()
        if not row:
            raise HTTPException(404, "key not found")
        new_key = await _generate_unique_key(conn)
        await conn.execute(
            "UPDATE proxy_api_keys SET api_key = ?, last_used_at = NULL WHERE id = ?",
            (new_key, key_id),
        )
        await conn.commit()

    await keys_cache.reload()
    return {"id": key_id, "api_key": new_key}


@router.get("/users/{user_id}/stats")
async def user_stats(
    user_id: int,
    days: int = Query(7, ge=1, le=90),
    _: dict = Depends(require_active_session),
):
    """Aggregated stats for one user — analogous to /accounts/{id}/stats."""
    row = await db.fetch_one(
        "SELECT id FROM proxy_users WHERE id = ?", (user_id,)
    )
    if not row:
        raise HTTPException(404, "user not found")
    return {
        "summary": await stats.user_usage_summary(user_id),
        "trend": await stats.user_daily_trend(user_id, days),
        "models": await stats.user_model_distribution(user_id, days),
    }


@router.get("/users/{user_id}/recent-logs")
async def user_recent_logs(
    user_id: int,
    limit: int = Query(50, ge=1, le=200),
    _: dict = Depends(require_active_session),
):
    """Last N request logs for one user."""
    row = await db.fetch_one(
        "SELECT id FROM proxy_users WHERE id = ?", (user_id,)
    )
    if not row:
        raise HTTPException(404, "user not found")
    result = await stats.search_logs(
        page=1, page_size=limit, user_id=user_id
    )
    return {"items": result["items"], "summary": result["summary"]}

