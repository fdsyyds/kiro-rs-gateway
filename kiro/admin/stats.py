# -*- coding: utf-8 -*-
"""Aggregation queries for the admin dashboard."""

import time
from datetime import datetime, timedelta, timezone
from typing import Any, Dict, List, Optional

from kiro.admin import db as admin_db

_TZ_CN = timezone(timedelta(hours=8))


def _today_cn() -> str:
    return datetime.now(_TZ_CN).strftime("%Y-%m-%d")


def _date_str(days_ago: int) -> str:
    d = datetime.now(_TZ_CN).date() - timedelta(days=days_ago)
    return d.strftime("%Y-%m-%d")


async def account_usage_summary(account_id: str) -> Dict[str, Any]:
    """
    Usage summary for a single account:
      today       — (success, failure)
      this_month  — (success, failure)
      avg_latency — ms across last 50 requests
      top_models  — top 3 models by count this month
    """
    today = _today_cn()
    month_prefix = today[:7]  # YYYY-MM

    today_row = await admin_db.fetch_one(
        "SELECT COALESCE(SUM(success_count),0) AS s, COALESCE(SUM(failure_count),0) AS f "
        "FROM account_usage_daily WHERE account_id = ? AND date = ?",
        (account_id, today),
    )
    month_row = await admin_db.fetch_one(
        "SELECT COALESCE(SUM(success_count),0) AS s, COALESCE(SUM(failure_count),0) AS f "
        "FROM account_usage_daily WHERE account_id = ? AND date LIKE ?",
        (account_id, f"{month_prefix}%"),
    )

    latency_rows = await admin_db.fetch_all(
        "SELECT latency_ms FROM request_logs "
        "WHERE account_id = ? AND latency_ms IS NOT NULL "
        "ORDER BY ts DESC LIMIT 50",
        (account_id,),
    )
    if latency_rows:
        avg_latency = int(sum(r["latency_ms"] for r in latency_rows) / len(latency_rows))
    else:
        avg_latency = 0

    top_model_rows = await admin_db.fetch_all(
        "SELECT model, SUM(success_count + failure_count) AS total "
        "FROM account_usage_daily "
        "WHERE account_id = ? AND date LIKE ? "
        "GROUP BY model ORDER BY total DESC LIMIT 3",
        (account_id, f"{month_prefix}%"),
    )

    tokens_row = await admin_db.fetch_one(
        "SELECT COALESCE(SUM(tokens),0) AS t FROM request_logs "
        "WHERE account_id = ? AND tokens IS NOT NULL",
        (account_id,),
    )

    today_tokens_row = await admin_db.fetch_one(
        "SELECT COALESCE(SUM(tokens),0) AS t FROM request_logs "
        "WHERE account_id = ? AND tokens IS NOT NULL AND ts >= ?",
        (account_id, int(datetime.now(_TZ_CN).replace(hour=0, minute=0, second=0, microsecond=0).timestamp())),
    )

    last_active_row = await admin_db.fetch_one(
        "SELECT ts FROM request_logs WHERE account_id = ? ORDER BY ts DESC LIMIT 1",
        (account_id,),
    )

    month_total = (month_row["s"] if month_row else 0) + (month_row["f"] if month_row else 0)
    success_rate = round((month_row["s"] / month_total) * 100, 1) if month_total > 0 else 0

    return {
        "today_success": today_row["s"] if today_row else 0,
        "today_failure": today_row["f"] if today_row else 0,
        "month_success": month_row["s"] if month_row else 0,
        "month_failure": month_row["f"] if month_row else 0,
        "avg_latency_ms": avg_latency,
        "total_tokens": tokens_row["t"] if tokens_row else 0,
        "today_tokens": today_tokens_row["t"] if today_tokens_row else 0,
        "last_active": last_active_row["ts"] if last_active_row else None,
        "success_rate": success_rate,
        "top_models": [
            {"model": r["model"], "total": r["total"]} for r in top_model_rows
        ],
    }


async def account_daily_trend(account_id: str, days: int = 7) -> List[Dict[str, Any]]:
    """Per-day success/failure totals for the last N days."""
    start = _date_str(days - 1)
    rows = await admin_db.fetch_all(
        "SELECT date, SUM(success_count) AS s, SUM(failure_count) AS f "
        "FROM account_usage_daily "
        "WHERE account_id = ? AND date >= ? "
        "GROUP BY date ORDER BY date ASC",
        (account_id, start),
    )
    lookup = {r["date"]: (r["s"] or 0, r["f"] or 0) for r in rows}

    trend = []
    for i in range(days - 1, -1, -1):
        d = _date_str(i)
        s, f = lookup.get(d, (0, 0))
        trend.append({"date": d, "success": s, "failure": f})
    return trend


async def account_model_distribution(
    account_id: str, days: int = 30
) -> List[Dict[str, Any]]:
    """Requests per model for an account over the last N days."""
    start = _date_str(days - 1)
    rows = await admin_db.fetch_all(
        "SELECT model, SUM(success_count) AS s, SUM(failure_count) AS f "
        "FROM account_usage_daily "
        "WHERE account_id = ? AND date >= ? "
        "GROUP BY model ORDER BY (s + f) DESC",
        (account_id, start),
    )
    return [
        {
            "model": r["model"],
            "success": r["s"] or 0,
            "failure": r["f"] or 0,
            "total": (r["s"] or 0) + (r["f"] or 0),
        }
        for r in rows
    ]


async def dashboard_summary() -> Dict[str, Any]:
    """Global counters shown on the Dashboard home page."""
    today = _today_cn()
    month_prefix = today[:7]

    today_row = await admin_db.fetch_one(
        "SELECT COALESCE(SUM(success_count),0) AS s, COALESCE(SUM(failure_count),0) AS f "
        "FROM account_usage_daily WHERE date = ?",
        (today,),
    )
    month_row = await admin_db.fetch_one(
        "SELECT COALESCE(SUM(success_count),0) AS s, COALESCE(SUM(failure_count),0) AS f "
        "FROM account_usage_daily WHERE date LIKE ?",
        (f"{month_prefix}%",),
    )

    hour_ago = int(time.time()) - 3600
    hour_row = await admin_db.fetch_one(
        "SELECT COUNT(*) AS c FROM request_logs WHERE ts >= ?",
        (hour_ago,),
    )

    account_count_row = await admin_db.fetch_one(
        "SELECT COUNT(*) AS c FROM accounts WHERE enabled = 1"
    )

    today_start = int(datetime.now(_TZ_CN).replace(hour=0, minute=0, second=0, microsecond=0).timestamp())
    today_tokens_row = await admin_db.fetch_one(
        "SELECT COALESCE(SUM(tokens),0) AS t FROM request_logs "
        "WHERE ts >= ? AND tokens IS NOT NULL",
        (today_start,),
    )

    return {
        "today_success": today_row["s"] if today_row else 0,
        "today_failure": today_row["f"] if today_row else 0,
        "month_success": month_row["s"] if month_row else 0,
        "month_failure": month_row["f"] if month_row else 0,
        "last_hour_requests": hour_row["c"] if hour_row else 0,
        "enabled_accounts": account_count_row["c"] if account_count_row else 0,
        "today_tokens": today_tokens_row["t"] if today_tokens_row else 0,
    }


async def global_daily_trend(days: int = 7) -> List[Dict[str, Any]]:
    start = _date_str(days - 1)
    rows = await admin_db.fetch_all(
        "SELECT date, SUM(success_count) AS s, SUM(failure_count) AS f "
        "FROM account_usage_daily WHERE date >= ? "
        "GROUP BY date ORDER BY date ASC",
        (start,),
    )
    lookup = {r["date"]: (r["s"] or 0, r["f"] or 0) for r in rows}
    out = []
    for i in range(days - 1, -1, -1):
        d = _date_str(i)
        s, f = lookup.get(d, (0, 0))
        out.append({"date": d, "success": s, "failure": f})
    return out


async def recent_logs(limit: int = 20, account_id: Optional[str] = None) -> List[Dict[str, Any]]:
    base_sql = (
        "SELECT rl.id, rl.ts, rl.account_id, rl.model, rl.status_code, "
        "rl.latency_ms, rl.tokens, rl.error_reason, rl.api_type, "
        "ai.email AS account_email, a.alias AS account_alias "
        "FROM request_logs rl "
        "LEFT JOIN account_info ai ON ai.account_id = rl.account_id "
        "LEFT JOIN accounts a ON a.id = rl.account_id "
    )
    if account_id:
        rows = await admin_db.fetch_all(
            base_sql + "WHERE rl.account_id = ? ORDER BY rl.ts DESC LIMIT ?",
            (account_id, limit),
        )
    else:
        rows = await admin_db.fetch_all(
            base_sql + "ORDER BY rl.ts DESC LIMIT ?",
            (limit,),
        )
    return [dict(r) for r in rows]


async def search_logs(
    page: int,
    page_size: int,
    account_id: Optional[str] = None,
    model: Optional[str] = None,
    status: Optional[str] = None,  # "success" | "failure"
) -> Dict[str, Any]:
    """Paginated log search."""
    where = []
    params: List[Any] = []
    if account_id:
        where.append("rl.account_id = ?")
        params.append(account_id)
    if model:
        where.append("rl.model = ?")
        params.append(model)
    if status == "success":
        where.append("rl.status_code BETWEEN 200 AND 299")
    elif status == "failure":
        where.append("(rl.status_code IS NULL OR rl.status_code >= 400)")

    where_sql = f"WHERE {' AND '.join(where)}" if where else ""

    count_row = await admin_db.fetch_one(
        f"SELECT COUNT(*) AS c FROM request_logs rl {where_sql}",
        tuple(params),
    )
    total = count_row["c"] if count_row else 0

    summary_row = await admin_db.fetch_one(
        f"SELECT COUNT(*) AS total, "
        f"SUM(CASE WHEN rl.status_code BETWEEN 200 AND 299 THEN 1 ELSE 0 END) AS success, "
        f"AVG(CASE WHEN rl.latency_ms IS NOT NULL THEN rl.latency_ms END) AS avg_latency, "
        f"COALESCE(SUM(rl.tokens),0) AS total_tokens "
        f"FROM request_logs rl {where_sql}",
        tuple(params),
    )

    offset = max(0, (page - 1) * page_size)
    rows = await admin_db.fetch_all(
        f"SELECT rl.id, rl.ts, rl.account_id, rl.model, rl.status_code, "
        f"rl.latency_ms, rl.tokens, rl.error_reason, rl.api_type, "
        f"ai.email AS account_email, a.alias AS account_alias "
        f"FROM request_logs rl "
        f"LEFT JOIN account_info ai ON ai.account_id = rl.account_id "
        f"LEFT JOIN accounts a ON a.id = rl.account_id "
        f"{where_sql} "
        f"ORDER BY rl.ts DESC LIMIT ? OFFSET ?",
        tuple(params) + (page_size, offset),
    )

    s_total = summary_row["total"] if summary_row else 0
    s_success = summary_row["success"] if summary_row else 0
    s_rate = round((s_success / s_total) * 100, 1) if s_total > 0 else 0

    return {
        "total": total,
        "page": page,
        "page_size": page_size,
        "summary": {
            "total_requests": s_total,
            "success_rate": s_rate,
            "avg_latency_ms": int(summary_row["avg_latency"]) if summary_row and summary_row["avg_latency"] else 0,
            "total_tokens": summary_row["total_tokens"] if summary_row else 0,
        },
        "items": [dict(r) for r in rows],
    }
