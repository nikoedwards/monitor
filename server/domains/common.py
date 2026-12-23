"""Shared dependencies, serializers, and the record query builder."""
from __future__ import annotations

import json
import math
import re
import sqlite3
from datetime import date, datetime, timedelta, timezone
from typing import Iterator

from fastapi import HTTPException

from ..db import db as _db
from ..app_identity import app_record_allowed, configured_app_ids
from ..brand_identity import PROFILES, official_creator_scope, official_record, creator_visible, profile
from ..records import record_to_dict
from ..relevance import (
    comu_search_candidate,
    google_news_record_is_relevant,
    marketing_payload_relevance,
    reddit_search_record_is_relevant,
)
from ..connectors.creators.evidence import enrich_creator_record_evidence
from ..connectors.creators.products import creator_product_queries, load_product_signals, match_record_to_products
from ..connectors.creators.runner import _creator_record_is_relevant


def get_conn() -> Iterator[sqlite3.Connection]:
    with _db() as conn:
        yield conn


def fetch_brand(conn: sqlite3.Connection, brand_id: str) -> dict:
    row = conn.execute("SELECT * FROM brands WHERE id = ?", (brand_id,)).fetchone()
    if not row:
        raise HTTPException(status_code=404, detail="Brand not found")
    return dict(row)


def require(value, message: str):
    if not value:
        raise HTTPException(status_code=400, detail=message)
    return value


# --------------------------------------------------------------- record query
RECORD_FIELD_MAP = {
    "brand_id": "brand_id",
    "product_id": "product_id",
    "link_id": "link_id",
    "source_id": "source_id",
    "data_type": "data_type",
    "dimension": "dimension",
    "channel": "channel",
    "platform": "platform",
    "sentiment": "sentiment",
    "intent": "intent",
    "region": "region",
}


def build_record_query(filters: dict) -> tuple[str, list]:
    clauses: list[str] = []
    params: list = []
    for key, column in RECORD_FIELD_MAP.items():
        value = filters.get(key)
        if value:
            clauses.append(f"{column} = ?")
            params.append(value)

    matched_product_id = filters.get("matched_product_id")
    if matched_product_id:
        clauses.append(
            "EXISTS (SELECT 1 FROM record_product_matches rpm "
            "WHERE rpm.record_id = records.id AND rpm.product_id = ?)"
        )
        params.append(matched_product_id)

    days = filters.get("days")
    start_date = filters.get("start_date")
    end_date = filters.get("end_date")
    if start_date:
        clauses.append("substr(occurred_at, 1, 10) >= ?")
        params.append(start_date)
    if end_date:
        clauses.append("substr(occurred_at, 1, 10) <= ?")
        params.append(end_date)
    if days and not start_date and not end_date:
        cutoff = (datetime.now(timezone.utc) - timedelta(days=max(int(days) - 1, 0))).date().isoformat()
        clauses.append("substr(occurred_at, 1, 10) >= ?")
        params.append(cutoff)

    q = filters.get("q")
    if q:
        like = f"%{q}%"
        clauses.append("(body LIKE ? OR title LIKE ? OR author LIKE ? OR platform LIKE ?)")
        params.extend([like, like, like, like])

    publication_domain = filters.get("publication_domain")
    publication_name = filters.get("publication_name")
    if publication_domain and publication_name:
        clauses.append(
            "(LOWER(COALESCE(json_extract(metrics_json, '$.publication_domain'), '')) = LOWER(?) "
            "OR (COALESCE(json_extract(metrics_json, '$.publication_domain'), '') = '' "
            "AND (LOWER(COALESCE(platform, '')) = LOWER(?) OR LOWER(COALESCE(platform, '')) = LOWER(?))))"
        )
        params.extend([publication_domain, publication_name, publication_domain])
    elif publication_domain:
        clauses.append(
            "LOWER(COALESCE(json_extract(metrics_json, '$.publication_domain'), '')) = LOWER(?)"
        )
        params.append(publication_domain)
    elif publication_name:
        clauses.append("LOWER(COALESCE(platform, '')) = LOWER(?)")
        params.append(publication_name)

    where = (" WHERE " + " AND ".join(clauses)) if clauses else ""
    return where, params


def query_records(conn: sqlite3.Connection, filters: dict, limit: int = 200, *,
                  include_sentiment_explanation: bool = True) -> list[dict]:
    where, params = build_record_query(filters)
    review_queue = bool(filters.get("reddit_review_queue"))
    if review_queue:
        where += (" AND " if where else " WHERE ") + "source_id = 'reddit_search'"
    requested = max(1, min(limit, 1000))
    # Match the day-range index, preserving timestamp order within each day.
    order = "occurred_at DESC"
    if filters.get("brand_id") and not review_queue:
        order = "substr(occurred_at, 1, 10) DESC, occurred_at DESC"
    rows = conn.execute(
        f"SELECT * FROM records{where} ORDER BY {order}",
        params,
    )
    records: list[dict] = []
    brand_names: dict[str, str] = {}
    brand_configs: dict[str, dict] = {}
    official_scopes = {}
    creator_brands: dict[str, dict] = {}
    creator_products: dict[str, list[dict]] = {}
    creator_product_queries_cache: dict[str, list[str]] = {}
    app_policies: dict[str, dict | None] = {}
    instagram_posts = set()
    for row in rows:
        if row["platform"] in {"app_store", "google_play"} or row["source_id"] in {"app_store_reviews", "google_play_reviews"}:
            app_brand_id = row["brand_id"] or ""
            if app_brand_id not in app_policies:
                app_policies[app_brand_id] = configured_app_ids(conn, app_brand_id)
            try:
                app_raw = json.loads(row["raw_json"] or "{}")
            except (TypeError, ValueError):
                app_raw = {}
            if not app_record_allowed({**dict(row), "raw": app_raw}, app_policies[app_brand_id]):
                continue
        if (
            row["source_id"] in {"google_news", "reddit_search"}
            or (row["dimension"] == "marketing" and row["channel"] in {"media", "social", "creators", "community", "ads"})
        ):
            try:
                raw = json.loads(row["raw_json"] or "{}")
            except (TypeError, ValueError):
                raw = {}
            brand_id = row["brand_id"] or ""
            if brand_id and brand_id not in brand_configs:
                brand_row = conn.execute("SELECT * FROM brands WHERE id = ?", (brand_id,)).fetchone()
                brand_configs[brand_id] = dict(brand_row) if brand_row else {}
                brand_names[brand_id] = brand_configs[brand_id].get("name") or ""
            relevance_record = {
                "source_id": row["source_id"],
                "author": row["author"],
                "metrics": json.loads(row["metrics_json"] or "{}") if row["channel"] == "ads" else {},
                "dimension": row["dimension"],
                "channel": row["channel"],
                "raw": raw,
                "url": row["url"],
                "title": row["title"],
                "body": row["body"],
            }
            brand_name = brand_names.get(brand_id) or None
            if review_queue:
                if not comu_search_candidate(brand_name, raw):
                    continue
                if reddit_search_record_is_relevant(relevance_record, brand_name):
                    continue
            if row["dimension"] == "marketing" and row["channel"] in {"media", "social", "creators", "community", "ads"}:
                allowed, _reason = marketing_payload_relevance(
                    {**relevance_record, "brand_id": brand_id},
                    brand_configs.get(brand_id) or {"name": brand_name or ""},
                )
                if not allowed:
                    continue
            if row["source_id"] == "google_news" and not google_news_record_is_relevant(
                relevance_record, brand_name
            ):
                continue
            if not review_queue and row["source_id"] == "reddit_search" and not reddit_search_record_is_relevant(
                relevance_record, brand_name
            ):
                continue
        if row["source_id"] == "social_accounts" and row["platform"] == "instagram":
            match = re.search(r"/(?:p|reel|tv)/([\w-]+)(?:[/?#]|$)", row["url"] or "")
            if match:
                identity = (row["brand_id"], match[1])
                if identity in instagram_posts:
                    continue
                instagram_posts.add(identity)
        item = record_to_dict(row, include_sentiment_explanation=include_sentiment_explanation)
        if row["channel"] == "creators" or row["data_type"] == "creator_post":
            brand_id = row["brand_id"] or ""
            if brand_id:
                if brand_id not in official_scopes:
                    official_scopes[brand_id] = official_creator_scope(conn, brand_id)
                if official_record(official_scopes[brand_id], item):
                    continue
                if brand_id not in creator_brands:
                    try:
                        brand_row = conn.execute("SELECT id, name, monitoring_keywords_json FROM brands WHERE id = ?", (brand_id,)).fetchone()
                    except sqlite3.OperationalError:
                        brand_row = None
                    creator_brands[brand_id] = dict(brand_row) if brand_row else {"id": brand_id}
                if brand_id not in creator_products:
                    try:
                        creator_products[brand_id] = load_product_signals(conn, brand_id)
                    except sqlite3.OperationalError:
                        creator_products[brand_id] = []
                try:
                    product_matches = match_record_to_products(item, creator_products.get(brand_id, []))
                except (TypeError, ValueError):
                    product_matches = []
                raw = item.get("raw") if isinstance(item.get("raw"), dict) else {}
                transcript_matches = raw.get("transcript_matches")
                transcript_hit = isinstance(transcript_matches, list) and bool(transcript_matches)
                brand_name = creator_brands.get(brand_id, {}).get("name") or ""
                brand_mentions = bool(
                    brand_name
                    and brand_name.casefold() in f"{item.get('title') or ''} {item.get('body') or ''}".casefold()
                )
                if brand_id not in creator_product_queries_cache:
                    try:
                        creator_product_queries_cache[brand_id] = creator_product_queries(conn, brand_id, limit=8)
                    except (sqlite3.OperationalError, TypeError, ValueError):
                        creator_product_queries_cache[brand_id] = []
                product_queries = creator_product_queries_cache[brand_id]
                has_collection_metadata = bool(
                    raw.get("query")
                    or raw.get("matched_queries")
                    or raw.get("collection_evidence")
                )
                key = profile(creator_brands.get(brand_id) or {})
                if key in PROFILES:
                    if not creator_visible(key, item):
                        continue
                elif has_collection_metadata and not _creator_record_is_relevant(
                    raw=raw,
                    brand=creator_brands.get(brand_id) or {},
                    products=creator_products.get(brand_id, []),
                    product_matches=product_matches,
                    transcript_hit=transcript_hit,
                    brand_mentions=brand_mentions,
                    product_queries=product_queries,
                ):
                    continue
                item = enrich_creator_record_evidence(item, brand=creator_brands.get(brand_id), product_matches=product_matches)
        records.append(item)
        if len(records) >= requested:
            break
    return records


def trend_by_day(records: list[dict], days: int = 14) -> list[dict]:
    today = datetime.now(timezone.utc).date()
    buckets = {(today - timedelta(days=offset)).isoformat(): {"date": (today - timedelta(days=offset)).isoformat(), "total": 0, "negative": 0} for offset in range(days)}
    for record in records:
        day = (record.get("occurred_at") or "")[:10]
        if day in buckets:
            buckets[day]["total"] += 1
            if record.get("sentiment") == "negative":
                buckets[day]["negative"] += 1
    return sorted(buckets.values(), key=lambda item: item["date"])


# --------------------------------------------------------------- time window
def _safe_date(value: str | None) -> date | None:
    if not value:
        return None
    try:
        return date.fromisoformat(str(value)[:10])
    except (TypeError, ValueError):
        return None


def weekly_summary_window() -> tuple[str, str]:
    end = datetime.now(timezone(timedelta(hours=8))).date()
    return (end - timedelta(days=6)).isoformat(), end.isoformat()


def resolve_window(days: int | None = None, start_date: str | None = None, end_date: str | None = None) -> tuple[str, str]:
    """Normalize (days | start_date | end_date) into a concrete [start, end] ISO date pair.

    Explicit start/end win; otherwise fall back to a trailing `days` window (default 30).
    """
    today = datetime.now(timezone.utc).date()
    end = _safe_date(end_date) or today
    start = _safe_date(start_date)
    if start is None:
        span = int(days) if days else 30
        start = end - timedelta(days=max(span - 1, 0))
    if start > end:
        start, end = end, start
    return start.isoformat(), end.isoformat()


def community_post_views(record: dict) -> int | None:
    """Public topic views, when supplied; replies and missing counts are not views."""
    if record.get("channel") != "community" or record.get("data_type") == "community_reply":
        return None
    value = (record.get("metrics") or {}).get("views")
    if value is None or isinstance(value, bool):
        return None
    try:
        number = float(value)
        return int(number) if math.isfinite(number) and number >= 0 else None
    except (TypeError, ValueError, OverflowError):
        return None


def build_trend(records: list[dict], start: str, end: str, weekly_threshold_days: int = 70) -> list[dict]:
    """Zero-filled sentiment trend across [start, end]; auto-switch to weekly buckets for long spans."""
    start_d = _safe_date(start) or (datetime.now(timezone.utc).date() - timedelta(days=29))
    end_d = _safe_date(end) or datetime.now(timezone.utc).date()
    if start_d > end_d:
        start_d, end_d = end_d, start_d
    weekly = (end_d - start_d).days + 1 > weekly_threshold_days

    def bucket_key(d: date) -> date:
        return d - timedelta(days=d.weekday()) if weekly else d

    buckets: dict[str, dict] = {}
    cursor = bucket_key(start_d)
    step = timedelta(days=7 if weekly else 1)
    while cursor <= end_d:
        key = cursor.isoformat()
        buckets[key] = {
            "date": key,
            "total": 0,
            "positive": 0,
            "neutral": 0,
            "negative": 0,
            "estimated_reach": 0,
            "community_views": None,
        }
        cursor += step

    for record in records:
        day = _safe_date((record.get("occurred_at") or "")[:10])
        if not day:
            continue
        key = bucket_key(day).isoformat()
        bucket = buckets.get(key)
        if bucket:
            bucket["total"] += 1
            sentiment = record.get("sentiment")
            if sentiment == "positive":
                bucket["positive"] += 1
            elif sentiment == "negative":
                bucket["negative"] += 1
            else:
                bucket["neutral"] += 1
            metrics = record.get("metrics") or {}
            views = community_post_views(record)
            if views is not None:
                bucket["community_views"] = (bucket["community_views"] or 0) + views
            try:
                bucket["estimated_reach"] += int(metrics.get("monthly_traffic") or metrics.get("estimated_reach") or 0)
            except (TypeError, ValueError):
                pass
    return sorted(buckets.values(), key=lambda item: item["date"])
