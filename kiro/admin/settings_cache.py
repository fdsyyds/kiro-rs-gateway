# -*- coding: utf-8 -*-
"""
Runtime settings resolver.

The admin panel writes whitelisted keys into app_settings (see routes.py).
This module is the single place the rest of the codebase reads them from,
so we can keep the DB access off the hot request path.

Design:
  - `reload_from_db()` pulls every row into the process-local `_overrides`
    dict. Called once during lifespan startup and again after every
    `PUT /admin/api/settings`.
  - Each `effective_*()` helper layers the override on top of the .env
    default the caller already has. If the override is empty/invalid we
    fall back to the default, so deleting a key in the UI restores the
    .env behavior.
  - `invalidate_cache()` only clears the proxy_api_key TTL cache; it is
    kept for backward compatibility with routes.py.
"""

import time
from typing import Dict, Optional

from loguru import logger

from kiro.admin import db as admin_db


# ---------------------------------------------------------------------------
# Proxy API key (TTL cache, read on every /v1/* request)
# ---------------------------------------------------------------------------
_CACHE_TTL_SECONDS = 5.0
_cache_value: Optional[str] = None
_cache_ts: float = 0.0


async def get_effective_proxy_api_key(env_fallback: str) -> str:
    """
    Return the active PROXY_API_KEY.

    Priority:
        1. app_settings.proxy_api_key (set via admin panel)
        2. env_fallback (normally PROXY_API_KEY from .env)
    """
    global _cache_value, _cache_ts

    now = time.time()
    if _cache_value is not None and now - _cache_ts < _CACHE_TTL_SECONDS:
        return _cache_value

    try:
        db_value = await admin_db.get_setting("proxy_api_key", "")
    except Exception:
        db_value = ""

    effective = db_value if db_value else env_fallback
    _cache_value = effective
    _cache_ts = now
    return effective


def invalidate_cache() -> None:
    """Force the next proxy-key lookup to re-read from SQLite."""
    global _cache_value, _cache_ts
    _cache_value = None
    _cache_ts = 0.0


# ---------------------------------------------------------------------------
# General runtime overrides (read-through cache populated at startup + after
# every settings write)
# ---------------------------------------------------------------------------
_overrides: Dict[str, str] = {}


async def reload_from_db() -> None:
    """Pull every app_settings row into the in-process override dict."""
    global _overrides
    try:
        values = await admin_db.get_all_settings()
        _overrides = {k: str(v) for k, v in values.items() if v is not None and str(v) != ""}
    except Exception as e:
        logger.warning(f"settings_cache reload failed: {e}")
        _overrides = {}


def _override(key: str) -> str:
    return _overrides.get(key, "") or ""


def effective_fake_reasoning_handling(env_default: str) -> str:
    """Return the active FAKE_REASONING_HANDLING mode."""
    v = _override("fake_reasoning_handling").strip().lower()
    if v in ("as_reasoning_content", "remove", "pass", "strip_tags", "include_as_text"):
        return v
    return env_default


def effective_log_retention_days(env_default: int) -> int:
    """Return the active admin log retention in days."""
    v = _override("log_retention_days").strip()
    if not v:
        return env_default
    try:
        n = int(v)
    except ValueError:
        return env_default
    return n if n > 0 else env_default


def effective_vpn_proxy_url(env_default: str) -> str:
    """
    Return the active VPN proxy URL.

    NOTE: httpx clients are built once at lifespan startup, so changing this
    via the admin panel takes effect only after a process restart. We still
    honor the override at startup so operators can move the proxy config
    from .env into the admin DB without touching config files.
    """
    return _override("vpn_proxy_url") or env_default


def resolve_proxy_url(account_proxy: str, env_default: str) -> str:
    """Account proxy > global DB setting > env default. Returns empty string if none."""
    if account_proxy:
        return account_proxy
    return effective_vpn_proxy_url(env_default)
