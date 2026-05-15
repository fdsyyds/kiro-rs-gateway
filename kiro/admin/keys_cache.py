# -*- coding: utf-8 -*-
"""
In-memory API key cache for the proxy gateway hot path.

Every `/v1/*` request needs to validate the caller's API key. Hitting
SQLite on every request would scale poorly and add latency to streaming
endpoints. Instead we keep an in-process dict that maps `api_key` to the
owning user/key metadata, and reload it whenever the admin panel mutates
users or keys.

Invariants:
- A key is in the cache iff (key.enabled = 1 AND user.enabled = 1).
- The hot path looks up the cache only; it does NOT inspect user state.
  When admin disables a user, all of that user's keys are removed from
  the cache immediately by the next reload(), so the hot path naturally
  rejects them.
- Cache reload is full-table SELECT. Both tables are tiny (a few rows
  to a few hundred at most), so this is sub-millisecond.

`last_used_at` updates are buffered in memory and flushed to SQLite by
a background task, to avoid a write per request.
"""

import asyncio
import contextvars
import secrets
import time
from typing import Dict, List, Optional

from loguru import logger

from kiro.admin import db as admin_db


_KEY_PREFIX = "kg-"
_KEY_BYTES = 24  # secrets.token_urlsafe(24) -> 32 url-safe chars

# api_key (full string, including prefix) -> user/key metadata
_key_to_user: Dict[str, Dict] = {}

# Snapshot of every user (enabled or not) keyed by id, for UI dropdowns
# and stat aggregation. Disabled users are still listed so the admin can
# re-enable them.
_users_by_id: Dict[int, Dict] = {}

# key_id -> latest used-at unix timestamp (only for keys currently in cache)
_last_used_dirty: Dict[int, int] = {}
_dirty_lock = asyncio.Lock()

_reload_lock = asyncio.Lock()
_flush_task: Optional[asyncio.Task] = None
_flush_interval_seconds = 60.0

# Per-request user id, set by the verify_*_api_key dependency and read by
# hooks._write when the request log row is inserted. asyncio tasks inherit
# the calling context, so the value flows to the fire-and-forget log task
# spawned by record_request.
current_user_id: contextvars.ContextVar[Optional[int]] = contextvars.ContextVar(
    "current_user_id", default=None
)


def set_current_user_id(user_id: Optional[int]) -> None:
    current_user_id.set(user_id)


def get_current_user_id() -> Optional[int]:
    return current_user_id.get()


def generate_api_key() -> str:
    """Return a fresh `kg-...` api key string."""
    return _KEY_PREFIX + secrets.token_urlsafe(_KEY_BYTES)


async def reload() -> None:
    """
    Rebuild the in-memory caches from SQLite.

    Call this once at startup, and after every admin mutation that
    touches proxy_users or proxy_api_keys (create/update/delete/toggle).
    """
    async with _reload_lock:
        users = await admin_db.fetch_all(
            "SELECT id, name, notes, enabled FROM proxy_users"
        )
        keys = await admin_db.fetch_all(
            "SELECT id, user_id, api_key, label, enabled, last_used_at "
            "FROM proxy_api_keys"
        )

        users_by_id: Dict[int, Dict] = {}
        for row in users:
            users_by_id[row["id"]] = {
                "id": row["id"],
                "name": row["name"],
                "notes": row["notes"],
                "enabled": bool(row["enabled"]),
            }

        new_map: Dict[str, Dict] = {}
        for row in keys:
            user = users_by_id.get(row["user_id"])
            if not user:
                continue
            if not user["enabled"] or not row["enabled"]:
                continue
            new_map[row["api_key"]] = {
                "user_id": user["id"],
                "user_name": user["name"],
                "key_id": row["id"],
                "key_label": row["label"],
            }

        global _key_to_user, _users_by_id
        _key_to_user = new_map
        _users_by_id = users_by_id

        logger.debug(
            f"keys_cache reload: {len(users_by_id)} users, "
            f"{len(new_map)} active keys"
        )


def lookup(api_key: str) -> Optional[Dict]:
    """O(1) hot-path validation. Returns metadata dict or None."""
    if not api_key:
        return None
    return _key_to_user.get(api_key)


def list_users() -> List[Dict]:
    """All known users (enabled + disabled). For UI dropdowns."""
    return list(_users_by_id.values())


def get_user(user_id: int) -> Optional[Dict]:
    """Look up a single user from the in-memory snapshot."""
    return _users_by_id.get(user_id)


def has_any_user() -> bool:
    """Quick check used by startup logging."""
    return bool(_users_by_id)


def mark_used(key_id: int) -> None:
    """
    Record that a key was just used. Buffered in memory; flushed by the
    background task. Safe to call from sync code (just dict assignment).
    """
    _last_used_dirty[key_id] = int(time.time())


async def _flush_last_used() -> None:
    """Push buffered last_used_at values to SQLite."""
    async with _dirty_lock:
        if not _last_used_dirty:
            return
        snapshot = dict(_last_used_dirty)
        _last_used_dirty.clear()

    try:
        async with admin_db.connection() as db:
            for key_id, ts in snapshot.items():
                await db.execute(
                    "UPDATE proxy_api_keys SET last_used_at = ? WHERE id = ?",
                    (ts, key_id),
                )
            await db.commit()
    except Exception as e:
        # Re-enqueue on failure so we don't lose the data
        logger.warning(f"keys_cache flush failed, re-enqueueing: {e}")
        async with _dirty_lock:
            for key_id, ts in snapshot.items():
                _last_used_dirty.setdefault(key_id, ts)


async def _flush_loop() -> None:
    """Background coroutine: flush every _flush_interval_seconds."""
    try:
        while True:
            await asyncio.sleep(_flush_interval_seconds)
            await _flush_last_used()
    except asyncio.CancelledError:
        await _flush_last_used()
        raise


def start_background_flush() -> None:
    """Spawn the background flush task. Idempotent."""
    global _flush_task
    if _flush_task is not None and not _flush_task.done():
        return
    _flush_task = asyncio.create_task(_flush_loop(), name="keys_cache_flush")


async def stop_background_flush() -> None:
    """Cancel the flush task and force a final flush."""
    global _flush_task
    if _flush_task is None:
        await _flush_last_used()
        return
    _flush_task.cancel()
    try:
        await _flush_task
    except asyncio.CancelledError:
        pass
    _flush_task = None
