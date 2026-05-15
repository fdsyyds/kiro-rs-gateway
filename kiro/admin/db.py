# -*- coding: utf-8 -*-
"""
Admin database layer.

All persistent state for the admin backend lives in a single SQLite database
(admin.db by default). This replaces the legacy credentials.json + state.json
files so Docker deployments only need to mount one file.

Tables:
  admin_users          - Admin panel login accounts
  admin_sessions       - Logged-in session tokens
  accounts             - Kiro account configurations (replaces credentials.json)
  account_state        - Per-account runtime state (replaces state.json)
  app_state            - Global runtime state (current sticky index, etc.)
  account_usage_daily  - Aggregated per-day usage for charts
  request_logs         - Recent requests (auto-cleaned after retention window)
  app_settings         - Hot-updatable configuration
  proxy_users          - Gateway end-users (one row per person/team)
  proxy_api_keys       - API keys issued to proxy_users (1:N)
"""

import asyncio
import time
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any, AsyncIterator, Optional

import aiosqlite
from loguru import logger


SCHEMA_SQL = """
CREATE TABLE IF NOT EXISTS admin_users (
    id                   INTEGER PRIMARY KEY AUTOINCREMENT,
    username             TEXT    NOT NULL UNIQUE,
    password_hash        TEXT    NOT NULL,
    password_salt        TEXT    NOT NULL,
    must_change_password INTEGER NOT NULL DEFAULT 0,
    created_at           INTEGER NOT NULL,
    last_login_at        INTEGER
);

CREATE TABLE IF NOT EXISTS admin_sessions (
    token      TEXT    PRIMARY KEY,
    user_id    INTEGER NOT NULL,
    created_at INTEGER NOT NULL,
    expires_at INTEGER NOT NULL,
    FOREIGN KEY (user_id) REFERENCES admin_users(id) ON DELETE CASCADE
);

CREATE INDEX IF NOT EXISTS idx_admin_sessions_expires ON admin_sessions(expires_at);

CREATE TABLE IF NOT EXISTS accounts (
    id          TEXT    PRIMARY KEY,
    alias       TEXT    NOT NULL,
    type        TEXT    NOT NULL,
    config_json TEXT    NOT NULL,
    priority    INTEGER NOT NULL DEFAULT 100,
    weight      INTEGER NOT NULL DEFAULT 1,
    enabled     INTEGER NOT NULL DEFAULT 1,
    created_at  INTEGER NOT NULL,
    updated_at  INTEGER NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_accounts_enabled ON accounts(enabled);
CREATE INDEX IF NOT EXISTS idx_accounts_priority ON accounts(priority);

CREATE TABLE IF NOT EXISTS account_state (
    account_id          TEXT    PRIMARY KEY,
    failures            INTEGER NOT NULL DEFAULT 0,
    last_failure_time   REAL    NOT NULL DEFAULT 0,
    models_cached_at    REAL    NOT NULL DEFAULT 0,
    total_requests      INTEGER NOT NULL DEFAULT 0,
    successful_requests INTEGER NOT NULL DEFAULT 0,
    failed_requests     INTEGER NOT NULL DEFAULT 0,
    last_error_at       INTEGER,
    last_error_code     INTEGER,
    last_error_reason   TEXT,
    token_expires_at    INTEGER,
    FOREIGN KEY (account_id) REFERENCES accounts(id) ON DELETE CASCADE
);

CREATE TABLE IF NOT EXISTS app_state (
    key   TEXT PRIMARY KEY,
    value TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS account_usage_daily (
    id               INTEGER PRIMARY KEY AUTOINCREMENT,
    account_id       TEXT    NOT NULL,
    date             TEXT    NOT NULL,
    model            TEXT    NOT NULL,
    success_count    INTEGER NOT NULL DEFAULT 0,
    failure_count    INTEGER NOT NULL DEFAULT 0,
    total_latency_ms INTEGER NOT NULL DEFAULT 0,
    UNIQUE (account_id, date, model)
);

CREATE INDEX IF NOT EXISTS idx_usage_account_date ON account_usage_daily(account_id, date);
CREATE INDEX IF NOT EXISTS idx_usage_date ON account_usage_daily(date);

CREATE TABLE IF NOT EXISTS request_logs (
    id           INTEGER PRIMARY KEY AUTOINCREMENT,
    ts           INTEGER NOT NULL,
    account_id   TEXT,
    model        TEXT,
    status_code  INTEGER,
    latency_ms   INTEGER,
    tokens       INTEGER,
    error_reason TEXT,
    api_type     TEXT,
    client_key   TEXT
);

CREATE INDEX IF NOT EXISTS idx_request_logs_ts ON request_logs(ts);
CREATE INDEX IF NOT EXISTS idx_request_logs_account ON request_logs(account_id);

CREATE TABLE IF NOT EXISTS app_settings (
    key        TEXT PRIMARY KEY,
    value      TEXT NOT NULL,
    updated_at INTEGER NOT NULL
);

CREATE TABLE IF NOT EXISTS account_info (
    account_id          TEXT    PRIMARY KEY,
    email               TEXT,
    user_id             TEXT,
    subscription_type   TEXT,
    subscription_title  TEXT,
    usage_current       REAL    NOT NULL DEFAULT 0,
    usage_limit         REAL    NOT NULL DEFAULT 0,
    next_reset_date     TEXT,
    trial_current       REAL    NOT NULL DEFAULT 0,
    trial_limit         REAL    NOT NULL DEFAULT 0,
    trial_status        TEXT,
    trial_expires_at    INTEGER,
    ban_status          TEXT    NOT NULL DEFAULT 'ACTIVE',
    ban_reason          TEXT,
    ban_time            INTEGER,
    profile_arn         TEXT,
    last_refresh_at     INTEGER,
    last_refresh_error  TEXT,
    FOREIGN KEY (account_id) REFERENCES accounts(id) ON DELETE CASCADE
);

CREATE TABLE IF NOT EXISTS proxy_users (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    name        TEXT    NOT NULL UNIQUE,
    notes       TEXT,
    enabled     INTEGER NOT NULL DEFAULT 1,
    created_at  INTEGER NOT NULL,
    updated_at  INTEGER NOT NULL
);

CREATE TABLE IF NOT EXISTS proxy_api_keys (
    id           INTEGER PRIMARY KEY AUTOINCREMENT,
    user_id      INTEGER NOT NULL,
    api_key      TEXT    NOT NULL UNIQUE,
    label        TEXT,
    enabled      INTEGER NOT NULL DEFAULT 1,
    last_used_at INTEGER,
    created_at   INTEGER NOT NULL,
    FOREIGN KEY (user_id) REFERENCES proxy_users(id) ON DELETE CASCADE
);

CREATE INDEX IF NOT EXISTS idx_proxy_api_keys_user ON proxy_api_keys(user_id);
CREATE INDEX IF NOT EXISTS idx_proxy_api_keys_enabled ON proxy_api_keys(enabled);
"""


_db_path: Optional[str] = None
_init_lock = asyncio.Lock()


async def _migrate_add_column(
    db: aiosqlite.Connection, table: str, column: str, col_def: str
) -> None:
    """ALTER TABLE ... ADD COLUMN if the column doesn't already exist."""
    async with db.execute(f"PRAGMA table_info({table})") as cursor:
        rows = await cursor.fetchall()
    existing = {row[1] for row in rows}
    if column in existing:
        return
    try:
        await db.execute(f"ALTER TABLE {table} ADD COLUMN {column} {col_def}")
        logger.info(f"Migrated {table}: added column {column}")
    except Exception as e:
        logger.warning(f"Failed to add column {column} to {table}: {e}")


async def init_db(db_path: str) -> None:
    """
    Initialize the admin SQLite database.

    Creates schema if missing, applies PRAGMAs, and seeds a default admin
    user (username=admin, password=admin, must_change_password=1) if no
    users exist.

    Must be called once during app startup before any other admin DB
    operation. Safe to call multiple times (idempotent).
    """
    global _db_path

    async with _init_lock:
        path = Path(db_path).expanduser().resolve()
        path.parent.mkdir(parents=True, exist_ok=True)
        _db_path = str(path)

        async with aiosqlite.connect(_db_path) as db:
            await db.execute("PRAGMA journal_mode = WAL")
            await db.execute("PRAGMA synchronous = NORMAL")
            await db.execute("PRAGMA foreign_keys = ON")
            await db.executescript(SCHEMA_SQL)
            await db.commit()

            # Lightweight column migrations for existing databases.
            await _migrate_add_column(db, "accounts", "weight", "INTEGER NOT NULL DEFAULT 1")
            await _migrate_add_column(db, "account_state", "model_cooldowns_json", "TEXT")
            await _migrate_add_column(db, "request_logs", "tokens", "INTEGER")
            await _migrate_add_column(db, "request_logs", "user_id", "INTEGER")
            await db.execute(
                "CREATE INDEX IF NOT EXISTS idx_request_logs_user "
                "ON request_logs(user_id)"
            )
            await db.commit()

            async with db.execute("SELECT COUNT(*) FROM admin_users") as cursor:
                row = await cursor.fetchone()
                user_count = row[0] if row else 0

            if user_count == 0:
                # Import here to avoid circular import during module load
                from kiro.admin.auth import hash_password

                salt, pwd_hash = hash_password("admin")
                now = int(time.time())
                await db.execute(
                    "INSERT INTO admin_users "
                    "(username, password_hash, password_salt, must_change_password, created_at) "
                    "VALUES (?, ?, ?, 1, ?)",
                    ("admin", pwd_hash, salt, now),
                )
                await db.commit()
                logger.warning(
                    "Admin backend initialized. Default credentials: admin/admin "
                    "(you will be required to change the password on first login)"
                )
            else:
                logger.info(f"Admin database ready: {_db_path}")


def get_db_path() -> str:
    if _db_path is None:
        raise RuntimeError(
            "Admin database not initialized. Call kiro.admin.db.init_db() first."
        )
    return _db_path


@asynccontextmanager
async def connection() -> AsyncIterator[aiosqlite.Connection]:
    """
    Open a fresh SQLite connection for a single logical operation.

    Usage:
        async with connection() as db:
            await db.execute(...)
            await db.commit()

    Yields a connection with row_factory=Row and foreign keys enabled.
    """
    async with aiosqlite.connect(get_db_path()) as db:
        db.row_factory = aiosqlite.Row
        await db.execute("PRAGMA foreign_keys = ON")
        yield db


async def fetch_one(query: str, params: tuple = ()) -> Optional[aiosqlite.Row]:
    async with connection() as db:
        async with db.execute(query, params) as cursor:
            return await cursor.fetchone()


async def fetch_all(query: str, params: tuple = ()) -> list:
    async with connection() as db:
        async with db.execute(query, params) as cursor:
            return list(await cursor.fetchall())


async def execute(query: str, params: tuple = ()) -> int:
    """Execute a write statement and return lastrowid."""
    async with connection() as db:
        cursor = await db.execute(query, params)
        last_id = cursor.lastrowid
        await db.commit()
        return last_id or 0


async def get_app_state(key: str, default: Optional[str] = None) -> Optional[str]:
    row = await fetch_one("SELECT value FROM app_state WHERE key = ?", (key,))
    return row["value"] if row else default


async def set_app_state(key: str, value: str) -> None:
    await execute(
        "INSERT INTO app_state (key, value) VALUES (?, ?) "
        "ON CONFLICT(key) DO UPDATE SET value = excluded.value",
        (key, value),
    )


async def get_setting(key: str, default: Optional[str] = None) -> Optional[str]:
    row = await fetch_one("SELECT value FROM app_settings WHERE key = ?", (key,))
    return row["value"] if row else default


async def set_setting(key: str, value: str) -> None:
    now = int(time.time())
    await execute(
        "INSERT INTO app_settings (key, value, updated_at) VALUES (?, ?, ?) "
        "ON CONFLICT(key) DO UPDATE SET value = excluded.value, updated_at = excluded.updated_at",
        (key, value, now),
    )


async def delete_setting(key: str) -> None:
    """Remove a setting row so the caller falls back to the .env default."""
    await execute("DELETE FROM app_settings WHERE key = ?", (key,))


async def get_all_settings() -> dict:
    rows = await fetch_all("SELECT key, value FROM app_settings")
    return {row["key"]: row["value"] for row in rows}


async def cleanup_expired_sessions() -> int:
    """Delete sessions whose expires_at has passed. Returns rows deleted."""
    async with connection() as db:
        now = int(time.time())
        cursor = await db.execute("DELETE FROM admin_sessions WHERE expires_at < ?", (now,))
        await db.commit()
        return cursor.rowcount or 0


async def cleanup_old_request_logs(retention_days: int) -> int:
    """Delete request_logs older than retention window. Returns rows deleted."""
    async with connection() as db:
        cutoff = int(time.time()) - retention_days * 86400
        cursor = await db.execute("DELETE FROM request_logs WHERE ts < ?", (cutoff,))
        await db.commit()
        return cursor.rowcount or 0
