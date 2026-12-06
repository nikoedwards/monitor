"""Connector control console: list sources + trigger collection + monitoring status."""
from __future__ import annotations

import sqlite3
from datetime import datetime, timedelta, timezone

from fastapi import APIRouter, Depends, HTTPException

from ..browser_jobs import meta_retry_interval
from ..config import CREDENTIALS, SCHEDULER_ENABLED, SCHEDULER_SECONDS
from ..connectors.base import run_collector
from ..connectors.registry import REGISTRY, get_spec
from ..connectors.reddit_schedule import next_reddit_collection
from ..connectors.social import social_account_status, social_next_collect_at
from .common import fetch_brand, get_conn

router = APIRouter(prefix="/api/sources", tags=["sources"])


def _parse_dt(value: str | None) -> datetime | None:
    if not value:
        return None
    try:
        parsed = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
        if parsed.tzinfo is None:
            parsed = parsed.replace(tzinfo=timezone.utc)
        return parsed
    except (TypeError, ValueError):
        return None


def _cadence_delta(cadence: str) -> timedelta:
    value = (cadence or "daily").lower()
    if value == "hourly":
        return timedelta(hours=1)
    if value == "weekly":
        return timedelta(days=7)
    return timedelta(days=1)


def _next_collect_at(last_collect_at: str | None, cadence: str, now: datetime) -> datetime:
    """Return the next elapsed-cadence deadline for a source.

    The scheduler uses the same elapsed cadence when deciding whether a source
    is due. Keeping this calculation in the status endpoint makes the UI show
    the actual source deadline instead of estimating from an unrelated source.
    """
    last = _parse_dt(last_collect_at)
    if last is None:
        return now
    return last.astimezone(timezone.utc) + _cadence_delta(cadence)


@router.get("")
def list_sources(conn: sqlite3.Connection = Depends(get_conn)):
    rows = conn.execute("SELECT * FROM sources ORDER BY tier, category, name").fetchall()
    sources = []
    for row in rows:
        item = dict(row)
        item["needs_credentials"] = bool(item.get("needs_credentials"))
        sources.append(item)
    credentials = {key: bool(value) for key, value in CREDENTIALS.items()}
    return {"sources": sources, "credentials": credentials}


@router.post("/{source_id}/collect")
def collect_source(
    source_id: str,
    brand_id: str,
    lookback_days: int | None = None,
    link_id: str | None = None,
    conn: sqlite3.Connection = Depends(get_conn),
):
    spec = get_spec(source_id)
    if not spec:
        raise HTTPException(status_code=404, detail="Source not found")
    brand = fetch_brand(conn, brand_id)
    collector_brand = dict(brand)
    if source_id == "social_accounts":
        collector_brand["_force_collect"] = True
        if link_id:
            row = conn.execute("SELECT id FROM links WHERE id=? AND brand_id=? AND channel='social' "
                               "AND dimension='marketing' AND status='active'", (link_id, brand_id)).fetchone()
            if not row:
                raise HTTPException(status_code=404, detail="未找到启用的社媒账号")
            collector_brand["_social_link_id"] = link_id
    if lookback_days is not None:
        collector_brand["_collection_lookback_days"] = max(1, min(int(lookback_days), 30))
    result = run_collector(conn, spec, collector_brand)
    if source_id == "social_accounts" and link_id and result["status"] != "skipped":
        account = conn.execute("SELECT last_status, last_error FROM links WHERE id=?", (link_id,)).fetchone()
        result["account_status"] = account["last_status"]
        result["account_message"] = account["last_error"]
    if lookback_days is not None:
        result["lookback_days"] = collector_brand["_collection_lookback_days"]
    return result


@router.get("/status")
def monitoring_status(
    brand_id: str | None = None,
    dimension: str = "marketing",
    conn: sqlite3.Connection = Depends(get_conn),
):
    """Per-dimension monitoring status: which connectors run, last/next run, scheduler mode."""
    specs = [s for s in REGISTRY if s.dimension == dimension]
    rows = {r["id"]: dict(r) for r in conn.execute("SELECT * FROM sources").fetchall()}
    brand_runs: dict[str, dict] = {}
    if brand_id:
        brand_runs = {
            r["source_id"]: dict(r)
            for r in conn.execute(
                "SELECT * FROM source_brand_runs WHERE brand_id = ?",
                (brand_id,),
            ).fetchall()
        }
    items: list[dict] = []
    last_run: datetime | None = None
    now = datetime.now(timezone.utc)
    next_due: datetime | None = None
    for spec in specs:
        row = rows.get(spec.id, {})
        run = brand_runs.get(spec.id, {})
        last_collect_at = run.get("last_collect_at") if brand_id else row.get("last_collect_at")
        parsed = _parse_dt(last_collect_at)
        if parsed and (last_run is None or parsed > last_run):
            last_run = parsed
        due_at = _next_collect_at(last_collect_at, spec.cadence, now)
        if spec.id == "meta_ads" and parsed:
            latest = run if brand_id else row
            due_at = parsed + meta_retry_interval(latest.get("last_status"), latest.get("last_error"), due_at - parsed)
        if spec.id == "reddit_search" and brand_id:
            due_at = next_reddit_collection(conn, brand_id, due_at, now)
        social = social_account_status(conn, brand_id) if spec.id == "social_accounts" else None
        if social and social["accounts"]:
            due_at = social_next_collect_at(conn, brand_id, now)
        if spec.status == "ready" and (next_due is None or due_at < next_due):
            next_due = due_at
        items.append({
            "id": spec.id,
            "name": spec.name,
            "category": spec.category,
            "sync_mode": spec.sync_mode,
            "status": spec.status,
            "cadence": spec.cadence,
            "last_collect_at": last_collect_at,
            "last_status": run.get("last_status") if brand_id else row.get("last_status"),
            "last_error": (run.get("last_error") if brand_id else row.get("last_error")) or "",
            "item_count": (run.get("item_count") or 0) if brand_id else (row.get("item_count") or 0),
            "next_collect_at": due_at.isoformat(),
            "due": due_at <= now,
        })
        if social:
            post_scope = " AND brand_id=?" if brand_id else ""
            latest = dict(conn.execute(
                "SELECT link_id,MAX(occurred_at) FROM records WHERE source_id='social_accounts' "
                "AND link_id IS NOT NULL" + post_scope + " GROUP BY link_id", (brand_id,) if brand_id else ()
            ).fetchall())
            items[-1]["accounts"] = [{**a, "latest_post_at": latest.get(a["id"])} for a in social["accounts"]]
            if social["accounts"]:
                items[-1]["last_status"] = social["status"]
                items[-1]["last_error"] = social["error"]

    interval = SCHEDULER_SECONDS
    # Marketing is connector-driven; sales is link-driven (scheduler runs it daily).
    has_active = any(s.status == "ready" and s.collect is not None for s in specs)
    next_run: datetime | None = None
    if SCHEDULER_ENABLED and (has_active or dimension == "sales"):
        if dimension == "sales":
            next_run = (last_run or now) + timedelta(days=1)
        else:
            # For connector-driven dimensions, report the earliest actual
            # source deadline. This is usually a daily source deadline rather
            # than the hourly scheduler loop interval.
            next_run = next_due or (now + timedelta(seconds=interval))

    return {
        "dimension": dimension,
        "scheduler": {"enabled": SCHEDULER_ENABLED, "interval_seconds": interval},
        "sources": items,
        "ready_count": sum(1 for s in specs if s.status == "ready"),
        "source_count": len(specs),
        "last_run": last_run.isoformat() if last_run else None,
        "next_run_estimate": next_run.isoformat() if next_run else None,
    }


@router.post("/refresh")
def monitoring_refresh(
    brand_id: str,
    dimension: str = "marketing",
    lookback_days: int | None = None,
    conn: sqlite3.Connection = Depends(get_conn),
):
    """Run all ready connectors for a dimension now.

    ``lookback_days`` is an operator-only recovery aid for a short outage. It
    widens the provider publication window while keeping the normal scheduler
    cadence unchanged; records remain deduplicated by their external IDs.
    """
    brand = fetch_brand(conn, brand_id)
    recovery_days = None
    if lookback_days is not None:
        recovery_days = max(1, min(int(lookback_days), 30))
    if dimension == "sales":
        from ..connectors.sales.runner import run_sales_collection

        summary = run_sales_collection(conn, brand)
        return {"dimension": dimension, "results": summary}

    results: list[dict] = []
    created = 0
    for spec in REGISTRY:
        if spec.dimension != dimension or spec.collect is None or spec.status != "ready":
            continue
        collector_brand = dict(brand)
        if spec.id == "social_accounts":
            collector_brand["_force_collect"] = True
        if recovery_days is not None:
            collector_brand["_collection_lookback_days"] = recovery_days
        res = run_collector(conn, spec, collector_brand)
        created += res.get("created", 0)
        results.append(res)
    return {
        "dimension": dimension,
        "lookback_days": recovery_days,
        "created": created,
        "results": results,
    }
