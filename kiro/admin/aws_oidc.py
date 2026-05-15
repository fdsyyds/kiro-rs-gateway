# -*- coding: utf-8 -*-
"""
Low-level AWS OIDC primitives for account import flows.

Ports the Kiro-Go (Quorinex/Kiro-Go) auth helpers to Python/httpx so the
admin panel can offer the same Builder ID / IdC / SSO-Token import flows
as the Go project.

Endpoints used:
  POST https://oidc.{region}.amazonaws.com/client/register
  POST https://oidc.{region}.amazonaws.com/device_authorization
  POST https://oidc.{region}.amazonaws.com/device_authorization/accept_user_code
  POST https://oidc.{region}.amazonaws.com/device_authorization/associate_token
  POST https://oidc.{region}.amazonaws.com/token
  GET  https://oidc.{region}.amazonaws.com/authorize?...          (browser redirect)
  GET  https://portal.sso.us-east-1.amazonaws.com/token/whoAmI
  POST https://portal.sso.us-east-1.amazonaws.com/session/device
"""

from __future__ import annotations

import asyncio
import base64
import hashlib
import os
import secrets
from dataclasses import dataclass
from typing import Any, Awaitable, Callable, Dict, List, Optional, Tuple
from urllib.parse import urlencode, urlparse, parse_qs

import httpx
from loguru import logger


DEFAULT_REGION = "us-east-1"
DEFAULT_START_URL = "https://view.awsapps.com/start"
PORTAL_BASE = "https://portal.sso.us-east-1.amazonaws.com"

SCOPES: List[str] = [
    "codewhisperer:completions",
    "codewhisperer:analysis",
    "codewhisperer:conversations",
    "codewhisperer:transformations",
    "codewhisperer:taskassist",
]

# Retry config for transient network errors (proxy / VPN flakiness).
# Does NOT retry HTTP status codes - only connection-level failures.
_RETRYABLE_EXC = (
    httpx.ConnectError,
    httpx.ReadError,
    httpx.WriteError,
    httpx.RemoteProtocolError,
    httpx.PoolTimeout,
    httpx.ConnectTimeout,
    httpx.ReadTimeout,
)
_MAX_ATTEMPTS = 3
_BASE_DELAY = 1.0


async def _with_retry(
    ctx: str, fn: Callable[[], Awaitable[httpx.Response]]
) -> httpx.Response:
    """Run fn() with exponential backoff on transient network errors."""
    last_exc: Optional[Exception] = None
    for attempt in range(_MAX_ATTEMPTS):
        try:
            return await fn()
        except _RETRYABLE_EXC as e:
            last_exc = e
            if attempt < _MAX_ATTEMPTS - 1:
                delay = _BASE_DELAY * (2 ** attempt)
                logger.warning(
                    f"{ctx}: network error ({type(e).__name__}: {e}), "
                    f"retrying in {delay}s (attempt {attempt + 1}/{_MAX_ATTEMPTS})"
                )
                await asyncio.sleep(delay)
            else:
                logger.error(
                    f"{ctx}: network error ({type(e).__name__}: {e}), "
                    f"giving up after {_MAX_ATTEMPTS} attempts"
                )
    # Unreachable unless all attempts failed; re-raise the last exception
    assert last_exc is not None
    raise last_exc


def _oidc_base(region: str) -> str:
    return f"https://oidc.{region or DEFAULT_REGION}.amazonaws.com"


def _raise_for_status(resp: httpx.Response, ctx: str) -> None:
    if resp.status_code == 200:
        return
    body = resp.text[:500]
    raise RuntimeError(f"{ctx} failed: HTTP {resp.status_code} {body}")


async def _post_json(url: str, payload: Dict[str, Any], headers: Optional[Dict[str, str]] = None) -> httpx.Response:
    hdrs = {"Content-Type": "application/json"}
    if headers:
        hdrs.update(headers)

    async def _do() -> httpx.Response:
        async with httpx.AsyncClient(timeout=30) as client:
            return await client.post(url, json=payload, headers=hdrs)

    return await _with_retry(f"POST {url}", _do)


async def _get(url: str, headers: Optional[Dict[str, str]] = None) -> httpx.Response:
    hdrs = {"Accept": "application/json"}
    if headers:
        hdrs.update(headers)

    async def _do() -> httpx.Response:
        async with httpx.AsyncClient(timeout=30) as client:
            return await client.get(url, headers=hdrs)

    return await _with_retry(f"GET {url}", _do)


# ---------------------------------------------------------------------------
# Client registration
# ---------------------------------------------------------------------------

@dataclass
class RegisteredClient:
    client_id: str
    client_secret: str


async def register_device_client(
    region: str, start_url: str = DEFAULT_START_URL, client_name: str = "Kiro Gateway"
) -> RegisteredClient:
    """Register an OIDC 'public' client for device-code grants."""
    resp = await _post_json(
        f"{_oidc_base(region)}/client/register",
        {
            "clientName": client_name,
            "clientType": "public",
            "scopes": SCOPES,
            "grantTypes": [
                "urn:ietf:params:oauth:grant-type:device_code",
                "refresh_token",
            ],
            "issuerUrl": start_url,
        },
    )
    _raise_for_status(resp, "client_register (device)")
    data = resp.json()
    return RegisteredClient(data["clientId"], data["clientSecret"])


async def register_authorization_code_client(
    region: str, start_url: str, redirect_uri: str, client_name: str = "Kiro Gateway"
) -> RegisteredClient:
    """Register an OIDC 'public' client for authorization_code + PKCE grants."""
    resp = await _post_json(
        f"{_oidc_base(region)}/client/register",
        {
            "clientName": client_name,
            "clientType": "public",
            "scopes": SCOPES,
            "grantTypes": ["authorization_code", "refresh_token"],
            "redirectUris": [redirect_uri],
            "issuerUrl": start_url,
        },
    )
    _raise_for_status(resp, "client_register (auth_code)")
    data = resp.json()
    return RegisteredClient(data["clientId"], data["clientSecret"])


# ---------------------------------------------------------------------------
# Device authorization
# ---------------------------------------------------------------------------

@dataclass
class DeviceAuth:
    device_code: str
    user_code: str
    verification_uri: str
    verification_uri_complete: str
    interval: int
    expires_in: int


async def start_device_authorization(
    region: str, client: RegisteredClient, start_url: str = DEFAULT_START_URL
) -> DeviceAuth:
    resp = await _post_json(
        f"{_oidc_base(region)}/device_authorization",
        {
            "clientId": client.client_id,
            "clientSecret": client.client_secret,
            "startUrl": start_url,
        },
    )
    _raise_for_status(resp, "device_authorization")
    data = resp.json()
    return DeviceAuth(
        device_code=data["deviceCode"],
        user_code=data["userCode"],
        verification_uri=data.get("verificationUri", ""),
        verification_uri_complete=data.get("verificationUriComplete", ""),
        interval=int(data.get("interval") or 5),
        expires_in=int(data.get("expiresIn") or 600),
    )


@dataclass
class TokenResponse:
    access_token: str
    refresh_token: str
    expires_in: int


async def poll_device_token(
    region: str, client: RegisteredClient, device_code: str
) -> Tuple[Optional[TokenResponse], str]:
    """
    Single-shot poll. Returns (token_or_None, status) where status is one of:
      "completed"  -> token is populated
      "pending"    -> user hasn't approved yet
      "slow_down"  -> caller should increase interval
      other string -> terminal error message
    """
    url = f"{_oidc_base(region)}/token"
    payload = {
        "clientId": client.client_id,
        "clientSecret": client.client_secret,
        "grantType": "urn:ietf:params:oauth:grant-type:device_code",
        "deviceCode": device_code,
    }

    async def _do() -> httpx.Response:
        async with httpx.AsyncClient(timeout=30) as http:
            return await http.post(
                url, json=payload, headers={"Content-Type": "application/json"}
            )

    resp = await _with_retry(f"POST {url}", _do)

    if resp.status_code == 200:
        data = resp.json()
        return (
            TokenResponse(
                access_token=data["accessToken"],
                refresh_token=data.get("refreshToken", ""),
                expires_in=int(data.get("expiresIn") or 3600),
            ),
            "completed",
        )

    if resp.status_code == 400:
        try:
            err = resp.json().get("error") or ""
        except Exception:
            err = ""
        if err == "authorization_pending":
            return None, "pending"
        if err == "slow_down":
            return None, "slow_down"
        if err == "expired_token":
            return None, "expired_token"
        if err == "access_denied":
            return None, "access_denied"
        return None, err or f"HTTP 400: {resp.text[:200]}"

    return None, f"HTTP {resp.status_code}: {resp.text[:200]}"


# ---------------------------------------------------------------------------
# PKCE helpers (authorization_code flow)
# ---------------------------------------------------------------------------

def generate_code_verifier() -> str:
    return base64.urlsafe_b64encode(secrets.token_bytes(32)).decode("ascii").rstrip("=")


def generate_code_challenge(verifier: str) -> str:
    digest = hashlib.sha256(verifier.encode("ascii")).digest()
    return base64.urlsafe_b64encode(digest).decode("ascii").rstrip("=")


def build_authorize_url(
    region: str,
    client_id: str,
    redirect_uri: str,
    state: str,
    code_challenge: str,
) -> str:
    params = {
        "response_type": "code",
        "client_id": client_id,
        "redirect_uri": redirect_uri,
        "scopes": ",".join(SCOPES),
        "state": state,
        "code_challenge": code_challenge,
        "code_challenge_method": "S256",
    }
    return f"{_oidc_base(region)}/authorize?{urlencode(params)}"


def parse_callback_url(callback_url: str) -> Tuple[str, str, str]:
    """Returns (code, state, error). Any of them may be empty."""
    parsed = urlparse(callback_url)
    q = parse_qs(parsed.query)
    return (
        (q.get("code") or [""])[0],
        (q.get("state") or [""])[0],
        (q.get("error") or [""])[0],
    )


async def exchange_authorization_code(
    region: str,
    client: RegisteredClient,
    code: str,
    code_verifier: str,
    redirect_uri: str,
) -> TokenResponse:
    resp = await _post_json(
        f"{_oidc_base(region)}/token",
        {
            "clientId": client.client_id,
            "clientSecret": client.client_secret,
            "grantType": "authorization_code",
            "redirectUri": redirect_uri,
            "code": code,
            "codeVerifier": code_verifier,
        },
    )
    _raise_for_status(resp, "exchange_authorization_code")
    data = resp.json()
    return TokenResponse(
        access_token=data["accessToken"],
        refresh_token=data.get("refreshToken", ""),
        expires_in=int(data.get("expiresIn") or 3600),
    )


# ---------------------------------------------------------------------------
# SSO Token cookie import (x-amz-sso_authn)
# ---------------------------------------------------------------------------

async def verify_sso_bearer(bearer_token: str) -> None:
    resp = await _get(
        f"{PORTAL_BASE}/token/whoAmI",
        headers={"Authorization": f"Bearer {bearer_token}", "Accept": "application/json"},
    )
    _raise_for_status(resp, "sso whoAmI")


async def get_device_session_token(bearer_token: str) -> str:
    url = f"{PORTAL_BASE}/session/device"
    headers = {
        "Authorization": f"Bearer {bearer_token}",
        "Content-Type": "application/json",
    }

    async def _do() -> httpx.Response:
        async with httpx.AsyncClient(timeout=30) as http:
            return await http.post(url, content=b"{}", headers=headers)

    resp = await _with_retry(f"POST {url}", _do)
    _raise_for_status(resp, "sso session/device")
    return resp.json()["token"]


async def accept_user_code(
    region: str, user_code: str, device_session_token: str
) -> Optional[Dict[str, str]]:
    resp = await _post_json(
        f"{_oidc_base(region)}/device_authorization/accept_user_code",
        {"userCode": user_code, "userSessionId": device_session_token},
        headers={"Referer": "https://view.awsapps.com/"},
    )
    _raise_for_status(resp, "accept_user_code")
    return resp.json().get("deviceContext")


async def associate_token(
    region: str, device_context: Dict[str, str], device_session_token: str
) -> None:
    resp = await _post_json(
        f"{_oidc_base(region)}/device_authorization/associate_token",
        {
            "deviceContext": {
                "deviceContextId": device_context.get("deviceContextId", ""),
                "clientId": device_context.get("clientId", ""),
                "clientType": device_context.get("clientType", ""),
            },
            "userSessionId": device_session_token,
        },
        headers={"Referer": "https://view.awsapps.com/"},
    )
    _raise_for_status(resp, "associate_token")


async def import_from_sso_token(
    bearer_token: str, region: str = DEFAULT_REGION, start_url: str = DEFAULT_START_URL
) -> Tuple[TokenResponse, RegisteredClient, str]:
    """
    Full 7-step SSO Token import. Returns (token, client, region).

    Raises RuntimeError with a descriptive stage prefix on failure.
    """
    region = region or DEFAULT_REGION

    # 1. Register a fresh OIDC client
    client = await register_device_client(region, start_url)

    # 2. Kick off device authorization to get device_code + user_code
    device = await start_device_authorization(region, client, start_url)

    # 3-4. Verify the pasted bearer token + swap it for a device session token
    await verify_sso_bearer(bearer_token)
    device_session_token = await get_device_session_token(bearer_token)

    # 5. Accept the user_code server-side (bypasses the browser consent step)
    ctx = await accept_user_code(region, device.user_code, device_session_token)

    # 6. Approve authorization
    if ctx:
        await associate_token(region, ctx, device_session_token)

    # 7. Poll /token once - should succeed immediately since we pre-approved
    import asyncio

    deadline = int(os.environ.get("KIRO_SSO_IMPORT_TIMEOUT", "15"))
    for _ in range(deadline):
        token, status = await poll_device_token(region, client, device.device_code)
        if status == "completed" and token is not None:
            return token, client, region
        if status in ("pending", "slow_down"):
            await asyncio.sleep(1)
            continue
        raise RuntimeError(f"SSO Token import failed at token poll: {status}")

    raise RuntimeError("SSO Token import timed out waiting for /token")
