# -*- coding: utf-8 -*-
"""
High-level account import flows for the admin panel.

All four Kiro-Go-style import methods live here:

  1. Builder ID device-code login
       start_builder_id_login()  ->  session_id, user_code, verification_uri
       poll_builder_id_auth()    ->  {"status": "pending"|"completed"|...}

  2. IdC / IAM Identity Center authorization-code + PKCE
       start_iam_sso_login()     ->  session_id, authorize_url
       complete_iam_sso_login()  ->  account config

  3. SSO Token cookie import (x-amz-sso_authn)
       import_sso_token()        ->  account config

  4. Raw JSON paste (two shapes)
       import_kiro_local_json()  -> Kiro IDE ~/.aws/sso/cache style, produces one account
       import_credentials_json() -> Kiro-Go credentials export, produces N accounts

Each successful import resolves to a dict of the shape expected by
AccountManager.add_account(). Sessions live in-memory (single-process server)
with a TTL sweeper.
"""

from __future__ import annotations

import asyncio
import json
import secrets
import time
from dataclasses import dataclass, field
from typing import Any, Dict, List, Optional, Tuple

from loguru import logger

from kiro.admin import aws_oidc


SESSION_TTL_SECONDS = 10 * 60  # mirrors Kiro-Go
_SWEEPER_STARTED = False


# ---------------------------------------------------------------------------
# Session store (in-memory)
# ---------------------------------------------------------------------------

@dataclass
class _OidcSession:
    session_id: str
    kind: str                    # "builder_id" | "iam_sso"
    client_id: str
    client_secret: str
    region: str
    start_url: str
    expires_at: float
    # device-code specific
    device_code: str = ""
    user_code: str = ""
    verification_uri: str = ""
    interval: int = 5
    # auth-code specific
    code_verifier: str = ""
    state: str = ""
    redirect_uri: str = ""


_sessions: Dict[str, _OidcSession] = {}
_sessions_lock = asyncio.Lock()


def _new_session_id() -> str:
    return secrets.token_urlsafe(24)


async def _put_session(sess: _OidcSession) -> None:
    async with _sessions_lock:
        _sessions[sess.session_id] = sess
    _ensure_sweeper()


async def _pop_session(session_id: str) -> Optional[_OidcSession]:
    async with _sessions_lock:
        return _sessions.pop(session_id, None)


async def _peek_session(session_id: str) -> Optional[_OidcSession]:
    async with _sessions_lock:
        return _sessions.get(session_id)


def _ensure_sweeper() -> None:
    global _SWEEPER_STARTED
    if _SWEEPER_STARTED:
        return
    _SWEEPER_STARTED = True

    async def _sweep() -> None:
        while True:
            try:
                await asyncio.sleep(60)
                now = time.time()
                async with _sessions_lock:
                    expired = [sid for sid, s in _sessions.items() if s.expires_at < now]
                    for sid in expired:
                        _sessions.pop(sid, None)
                if expired:
                    logger.debug(f"auth_flows: swept {len(expired)} expired session(s)")
            except asyncio.CancelledError:
                return
            except Exception as e:
                logger.warning(f"auth_flows sweeper error: {e}")

    try:
        loop = asyncio.get_running_loop()
        loop.create_task(_sweep())
    except RuntimeError:
        pass


# ---------------------------------------------------------------------------
# Builder ID (device code)
# ---------------------------------------------------------------------------

async def start_builder_id_login(region: str = "us-east-1") -> Dict[str, Any]:
    """
    Register OIDC client + start device authorization.

    Returns:
      {
        "session_id": "...",
        "user_code": "ABCD-1234",
        "verification_uri": "https://view.awsapps.com/start#/device?user_code=...",
        "interval": 5,
        "expires_in": 600
      }
    """
    region = region or "us-east-1"
    client = await aws_oidc.register_device_client(region)
    device = await aws_oidc.start_device_authorization(region, client)

    verification_uri = device.verification_uri_complete or device.verification_uri

    session = _OidcSession(
        session_id=_new_session_id(),
        kind="builder_id",
        client_id=client.client_id,
        client_secret=client.client_secret,
        region=region,
        start_url=aws_oidc.DEFAULT_START_URL,
        expires_at=time.time() + min(device.expires_in, SESSION_TTL_SECONDS),
        device_code=device.device_code,
        user_code=device.user_code,
        verification_uri=verification_uri,
        interval=device.interval,
    )
    await _put_session(session)

    return {
        "session_id": session.session_id,
        "user_code": device.user_code,
        "verification_uri": verification_uri,
        "interval": device.interval,
        "expires_in": device.expires_in,
    }


async def poll_builder_id_auth(session_id: str) -> Dict[str, Any]:
    """
    Single-shot poll of the Builder ID token endpoint.

    Returns one of:
      {"status": "pending"}
      {"status": "slow_down", "interval": 10}
      {"status": "completed", "account_config": {...}}
      {"status": "error", "error": "..."}    terminal

    On "completed" the session is deleted and caller should create the account
    via AccountManager.add_account(type="refresh_token", config=account_config).
    """
    sess = await _peek_session(session_id)
    if not sess or sess.kind != "builder_id":
        return {"status": "error", "error": "session not found"}
    if time.time() > sess.expires_at:
        await _pop_session(session_id)
        return {"status": "error", "error": "session expired"}

    client = aws_oidc.RegisteredClient(sess.client_id, sess.client_secret)
    token, status = await aws_oidc.poll_device_token(sess.region, client, sess.device_code)

    if status == "pending":
        return {"status": "pending"}
    if status == "slow_down":
        sess.interval += 5
        return {"status": "slow_down", "interval": sess.interval}
    if status == "completed" and token is not None:
        await _pop_session(session_id)
        return {
            "status": "completed",
            "account_config": _build_oidc_account_config(
                token=token,
                client=client,
                region=sess.region,
                start_url=sess.start_url,
                auth_method="idc",
                provider="BuilderId",
            ),
        }

    await _pop_session(session_id)
    return {"status": "error", "error": status or "unknown"}


# ---------------------------------------------------------------------------
# IAM Identity Center (authorization_code + PKCE)
# ---------------------------------------------------------------------------

async def start_iam_sso_login(
    start_url: str, region: str = "us-east-1"
) -> Dict[str, Any]:
    """
    Register client + build authorize URL.

    Returns:
      {
        "session_id": "...",
        "authorize_url": "https://oidc.us-east-1.amazonaws.com/authorize?...",
        "expires_in": 600
      }
    """
    if not start_url:
        raise ValueError("start_url is required for IdC login")
    region = region or "us-east-1"
    redirect_uri = "http://127.0.0.1/oauth/callback"

    client = await aws_oidc.register_authorization_code_client(
        region=region, start_url=start_url, redirect_uri=redirect_uri
    )
    code_verifier = aws_oidc.generate_code_verifier()
    code_challenge = aws_oidc.generate_code_challenge(code_verifier)
    state = secrets.token_urlsafe(24)

    authorize_url = aws_oidc.build_authorize_url(
        region=region,
        client_id=client.client_id,
        redirect_uri=redirect_uri,
        state=state,
        code_challenge=code_challenge,
    )

    session = _OidcSession(
        session_id=_new_session_id(),
        kind="iam_sso",
        client_id=client.client_id,
        client_secret=client.client_secret,
        region=region,
        start_url=start_url,
        expires_at=time.time() + SESSION_TTL_SECONDS,
        code_verifier=code_verifier,
        state=state,
        redirect_uri=redirect_uri,
    )
    await _put_session(session)

    return {
        "session_id": session.session_id,
        "authorize_url": authorize_url,
        "expires_in": SESSION_TTL_SECONDS,
    }


async def complete_iam_sso_login(session_id: str, callback_url: str) -> Dict[str, Any]:
    """
    Exchange a pasted callback URL for tokens and return account config.
    """
    sess = await _pop_session(session_id)
    if not sess or sess.kind != "iam_sso":
        raise RuntimeError("session not found")
    if time.time() > sess.expires_at:
        raise RuntimeError("session expired")

    code, state, error = aws_oidc.parse_callback_url(callback_url)
    if error:
        raise RuntimeError(f"authorization failed: {error}")
    if state != sess.state:
        raise RuntimeError("state mismatch")
    if not code:
        raise RuntimeError("no code in callback URL")

    client = aws_oidc.RegisteredClient(sess.client_id, sess.client_secret)
    token = await aws_oidc.exchange_authorization_code(
        region=sess.region,
        client=client,
        code=code,
        code_verifier=sess.code_verifier,
        redirect_uri=sess.redirect_uri,
    )

    return _build_oidc_account_config(
        token=token,
        client=client,
        region=sess.region,
        start_url=sess.start_url,
        auth_method="idc",
        provider="IamIdentityCenter",
    )


# ---------------------------------------------------------------------------
# SSO Token cookie import
# ---------------------------------------------------------------------------

async def import_sso_token(
    bearer_token: str, region: str = "us-east-1", start_url: str = aws_oidc.DEFAULT_START_URL
) -> Dict[str, Any]:
    token, client, resolved_region = await aws_oidc.import_from_sso_token(
        bearer_token=bearer_token, region=region, start_url=start_url
    )
    return _build_oidc_account_config(
        token=token,
        client=client,
        region=resolved_region,
        start_url=start_url,
        auth_method="idc",
        provider="SsoToken",
    )


# ---------------------------------------------------------------------------
# Kiro local JSON paste (single account)
# ---------------------------------------------------------------------------

def import_kiro_local_json(payload: Dict[str, Any]) -> Dict[str, Any]:
    """
    Accepts a JSON object that looks like one of:

    - Kiro IDE cache:
        {
          "refreshToken": "...", "accessToken": "...",
          "clientId": "...", "clientSecret": "...",
          "region": "us-east-1", "startUrl": "...",
          "expiresAt": "2026-01-01T00:00:00Z",
          "profileArn": "..."
        }

    - kirocli SQLite 'token' value (snake_case variant):
        {
          "refresh_token": "...", "access_token": "...",
          "client_id": "...", "client_secret": "...",
          "region": "us-east-1", "expires_at": "...",
          "profile_arn": "..."
        }

    Returns a config dict suitable for AccountManager.add_account().
    """
    if not isinstance(payload, dict):
        raise ValueError("payload must be a JSON object")

    refresh_token = _first(payload, "refreshToken", "refresh_token")
    if not refresh_token:
        raise ValueError("payload missing refreshToken")

    access_token = _first(payload, "accessToken", "access_token")
    client_id = _first(payload, "clientId", "client_id")
    client_secret = _first(payload, "clientSecret", "client_secret")
    region = _first(payload, "region") or "us-east-1"
    start_url = _first(payload, "startUrl", "start_url") or aws_oidc.DEFAULT_START_URL
    profile_arn = _first(payload, "profileArn", "profile_arn")
    # Preserve a pre-existing machine fingerprint from Kiro-Go / Kiro IDE exports
    # so imported accounts keep their "one account, one machine" identity.
    machine_id = _first(payload, "machineId", "machine_id")

    # Detect auth method: if OIDC fields present -> idc, else social.
    auth_method = "idc" if (client_id and client_secret) else "social"
    provider = payload.get("provider") or ("IamIdentityCenter" if auth_method == "idc" else "Social")

    return _clean(
        {
            "refresh_token": refresh_token,
            "access_token": access_token,
            "client_id": client_id,
            "client_secret": client_secret,
            "region": region,
            "start_url": start_url,
            "profile_arn": profile_arn,
            "auth_method": auth_method,
            "provider": provider,
            "machine_id": machine_id,
        }
    )


# ---------------------------------------------------------------------------
# Credentials JSON batch (N accounts)
# ---------------------------------------------------------------------------

def import_credentials_json(payload: Any) -> List[Dict[str, Any]]:
    """
    Accepts one of:

    - A Kiro-Go export:
        { "accounts": [ {Account}, ... ] }    (keys are camelCase)
    - A raw list:
        [ {Account}, ... ]
    - A single Account object (will be wrapped).

    Returns a list of {"alias": str, "config": dict, "priority": int, "weight": int}
    ready to hand to AccountManager.add_account().
    """
    if isinstance(payload, dict) and "accounts" in payload:
        raw_list = payload.get("accounts") or []
    elif isinstance(payload, list):
        raw_list = payload
    elif isinstance(payload, dict):
        raw_list = [payload]
    else:
        raise ValueError("payload must be an object, a list, or {\"accounts\":[...]}")

    out: List[Dict[str, Any]] = []
    for i, raw in enumerate(raw_list):
        if not isinstance(raw, dict):
            continue
        try:
            config = import_kiro_local_json(raw)
        except ValueError as e:
            logger.warning(f"skipping credential row #{i}: {e}")
            continue

        alias = (
            raw.get("nickname")
            or raw.get("alias")
            or raw.get("email")
            or raw.get("id")
            or f"imported-{i + 1}"
        )
        priority = int(raw.get("priority") or 100)
        weight = int(raw.get("weight") or 0)
        enabled = bool(raw.get("enabled", True))

        out.append(
            {
                "alias": str(alias),
                "config": config,
                "priority": priority,
                "weight": weight,
                "enabled": enabled,
            }
        )

    if not out:
        raise ValueError("no valid credentials rows found")

    return out


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------

def _first(d: Dict[str, Any], *keys: str) -> Optional[str]:
    for k in keys:
        v = d.get(k)
        if isinstance(v, str) and v.strip():
            return v.strip()
        if v not in (None, "", 0):
            return v
    return None


def _clean(d: Dict[str, Any]) -> Dict[str, Any]:
    return {k: v for k, v in d.items() if v not in (None, "")}


def _build_oidc_account_config(
    token: aws_oidc.TokenResponse,
    client: aws_oidc.RegisteredClient,
    region: str,
    start_url: str,
    auth_method: str,
    provider: str,
) -> Dict[str, Any]:
    return _clean(
        {
            "refresh_token": token.refresh_token,
            "access_token": token.access_token,
            "client_id": client.client_id,
            "client_secret": client.client_secret,
            "region": region,
            "start_url": start_url,
            "auth_method": auth_method,
            "provider": provider,
        }
    )
