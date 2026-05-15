# -*- coding: utf-8 -*-
"""
In-memory account metadata cache.

`request_logs` queries on the admin dashboard need to display the owning
account's email/alias alongside each log row. Joining `accounts` and
`account_info` on every query would slow the hot path and waste DB time
since account metadata almost never changes between writes.

Instead, we keep an in-process dict `account_id -> {alias, email}` that
the admin layer reloads after every mutation. Log rows are enriched in
Python after the SELECT, with no JOIN.

Same pattern as keys_cache. Tiny tables, sub-millisecond reload.
"""

import asyncio
from typing import Any, Dict, Optional

from loguru import logger

from kiro.admin import db as admin_db


_meta: Dict[str, Dict[str, Optional[str]]] = {}
_lock = asyncio.Lock()


async def reload() -> None:
    """Rebuild the in-memory cache from accounts + account_info."""
    async with _lock:
        accounts = await admin_db.fetch_all("SELECT id, alias FROM accounts")
        info_rows = await admin_db.fetch_all(
            "SELECT account_id, email FROM account_info"
        )
        info_by_id = {r["account_id"]: r["email"] for r in info_rows}

        new_meta: Dict[str, Dict[str, Optional[str]]] = {}
        for row in accounts:
            new_meta[row["id"]] = {
                "alias": row["alias"],
                "email": info_by_id.get(row["id"]),
            }

        global _meta
        _meta = new_meta
        logger.debug(f"account_meta_cache reload: {len(new_meta)} accounts")


def get(account_id: Optional[str]) -> Dict[str, Optional[str]]:
    """Return {'alias': ..., 'email': ...} for account_id, or empty dict."""
    if not account_id:
        return {"alias": None, "email": None}
    return _meta.get(account_id, {"alias": None, "email": None})


def enrich_log_row(row: Any) -> Dict[str, Any]:
    """
    Take a row from request_logs and add account_alias, account_email,
    and user_name. The keys_cache and this cache are read in-process,
    no DB hit.
    """
    # Lazy import to avoid circular dependency at module load time.
    from kiro.admin import keys_cache

    base = dict(row)
    account_id = base.get("account_id")
    user_id = base.get("user_id")

    meta = get(account_id)
    base["account_alias"] = meta["alias"]
    base["account_email"] = meta["email"]

    if user_id is not None:
        user = keys_cache.get_user(user_id)
        base["user_name"] = user["name"] if user else None
    else:
        base["user_name"] = None

    return base
