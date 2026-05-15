# -*- coding: utf-8 -*-
"""
Request-log and usage-stat hooks.

These are called by the OpenAI/Anthropic routes after each upstream request
completes. Writes are fire-and-forget (scheduled on the event loop) so the
request path never blocks on SQLite.
"""

import asyncio
import time
from datetime import datetime, timedelta, timezone
from typing import Optional

from loguru import logger

from kiro.admin import db as admin_db
from kiro.admin import keys_cache

_TZ_CN = timezone(timedelta(hours=8))


def _today_cn() -> str:
    return datetime.now(_TZ_CN).strftime("%Y-%m-%d")


async def _write(
    account_id: Optional[str],
    model: Optional[str],
    status_code: Optional[int],
    latency_ms: Optional[int],
    error_reason: Optional[str],
    api_type: str,
    success: bool,
    tokens: Optional[int] = None,
    user_id: Optional[int] = None,
) -> None:
    ts = int(time.time())
    today = _today_cn()

    try:
        async with admin_db.connection() as conn:
            await conn.execute(
                "INSERT INTO request_logs "
                "(ts, account_id, model, status_code, latency_ms, tokens, error_reason, api_type, user_id) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (ts, account_id, model, status_code, latency_ms, tokens, error_reason, api_type, user_id),
            )

            if account_id and model:
                success_delta = 1 if success else 0
                failure_delta = 0 if success else 1
                latency_delta = latency_ms or 0

                await conn.execute(
                    "INSERT INTO account_usage_daily "
                    "(account_id, date, model, success_count, failure_count, total_latency_ms) "
                    "VALUES (?, ?, ?, ?, ?, ?) "
                    "ON CONFLICT(account_id, date, model) DO UPDATE SET "
                    "  success_count = success_count + excluded.success_count, "
                    "  failure_count = failure_count + excluded.failure_count, "
                    "  total_latency_ms = total_latency_ms + excluded.total_latency_ms",
                    (
                        account_id,
                        today,
                        model,
                        success_delta,
                        failure_delta,
                        latency_delta,
                    ),
                )

            await conn.commit()
    except Exception as e:
        logger.debug(f"request_log write failed: {e}")


def record_request(
    account_id: Optional[str],
    model: Optional[str],
    status_code: Optional[int],
    latency_ms: Optional[int],
    error_reason: Optional[str],
    api_type: str,
    success: bool,
    tokens: Optional[int] = None,
) -> None:
    """
    Fire-and-forget request log write.

    Safe to call from inside request handlers; never raises.

    Pulls the current proxy user id from the keys_cache context var so
    callers (account_manager.report_*) don't need to pass it explicitly.
    """
    try:
        loop = asyncio.get_running_loop()
        user_id = keys_cache.get_current_user_id()
        loop.create_task(
            _write(account_id, model, status_code, latency_ms, error_reason, api_type, success, tokens, user_id)
        )
    except RuntimeError:
        # No running loop (shouldn't happen in FastAPI) - skip logging silently.
        pass


async def run_retention_cleanup(retention_days: int, interval_seconds: int) -> None:
    """
    Background task: periodically purge old request_logs.

    `retention_days` is the fallback (from .env). Each loop iteration we
    first check the admin-panel override so operators can tune retention
    without restarting.

    Kept separate from save_state_periodically so retention policy can be
    tuned independently of state flushing.
    """
    from kiro.admin import settings_cache

    while True:
        try:
            effective_days = settings_cache.effective_log_retention_days(retention_days)
            deleted = await admin_db.cleanup_old_request_logs(effective_days)
            if deleted:
                logger.debug(f"Purged {deleted} old request_logs rows (retention={effective_days}d)")
            expired = await admin_db.cleanup_expired_sessions()
            if expired:
                logger.debug(f"Purged {expired} expired admin sessions")
        except Exception as e:
            logger.warning(f"Retention cleanup failed: {e}")
        await asyncio.sleep(interval_seconds)
