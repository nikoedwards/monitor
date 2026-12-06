"""Connector specification and the shared collection runner."""
from __future__ import annotations

import sqlite3
import threading
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from typing import Callable, Optional

from ..config import has_credential
from ..records import insert_record_if_new, upsert_ad_observation
from ..relevance import marketing_payload_relevance
from ..util import utc_now

# A collector takes a db connection + a brand dict and returns record payloads.
CollectFn = Callable[[sqlite3.Connection, dict], list[dict]]


class CollectionBatch(list):
    """Collected records plus a status that survives partial account failures."""

    def __init__(self, records=(), *, status="ok", error="", on_persisted=None):
        super().__init__(records)
        self.status = status
        self.error = error
        self.on_persisted = on_persisted


@dataclass
class ConnectorSpec:
    id: str
    name: str
    category: str            # sales | media | social | ads | creators | community | voc | web | manual
    dimension: str           # sales | marketing | voc | web | platform
    tier: int                # 1 real now, 2 needs-credential, 3 paid/seam
    vendor: str = ""
    sync_mode: str = "scheduled"   # scheduled | manual | realtime
    cadence: str = "daily"
    credential_key: str = ""
    notes: str = ""
    collect: Optional[CollectFn] = field(default=None, repr=False)

    @property
    def needs_credentials(self) -> bool:
        return bool(self.credential_key)

    @property
    def status(self) -> str:
        if self.needs_credentials and not has_credential(self.credential_key):
            return "needs_credential"
        if self.tier >= 3 and self.collect is None:
            return "planned"
        if self.collect is None and self.category != "web":
            return "planned"
        return "ready"


# The service runs one application worker. Serialize manual and scheduled reads
# of the same account group without retaining a lock for every brand ever seen.
_SOCIAL_LOCKS = tuple(threading.Lock() for _ in range(64))
_REVIEW_RUNS: set[tuple[str, str]] = set()
_REVIEW_LOCK = threading.Lock()


def run_collector(conn: sqlite3.Connection, spec: ConnectorSpec, brand: dict) -> dict:
    """Execute a connector for a brand, persist new records, update source stats."""
    if spec.id in ("amazon_reviews", "dtc_reviews"):
        scope = (brand["id"], spec.id)
        with _REVIEW_LOCK:
            if scope in _REVIEW_RUNS:
                return {"source_id": spec.id, "created": 0, "filtered": 0, "status": "skipped",
                        "error": "销售渠道评论正在采集。"}
            _REVIEW_RUNS.add(scope)
        try:
            return _run_collector(conn, spec, brand)
        finally:
            with _REVIEW_LOCK:
                _REVIEW_RUNS.discard(scope)
    if spec.id == "social_accounts":
        lock = _SOCIAL_LOCKS[hash(brand.get("id")) % len(_SOCIAL_LOCKS)]
        if not lock.acquire(blocking=False):
            return {"source_id": spec.id, "created": 0, "filtered": 0, "status": "skipped",
                    "error": "已有社媒采集正在进行。"}
        try:
            return _run_collector(conn, spec, brand)
        finally:
            lock.release()
    if spec.id == "reddit_search":
        from .reddit_schedule import claim_reddit_collection, finish_reddit_collection

        lease = claim_reddit_collection(conn, brand["id"], datetime.now(timezone.utc))
        if not lease:
            return {"source_id": spec.id, "created": 0, "filtered": 0, "status": "skipped",
                    "error": "Reddit 正在采集或等待重试。"}
        result = _run_collector(conn, spec, brand)
        finish_reddit_collection(conn, brand["id"], lease, result, datetime.now(timezone.utc))
        return result
    return _run_collector(conn, spec, brand)


def _run_collector(conn: sqlite3.Connection, spec: ConnectorSpec, brand: dict) -> dict:
    result = {"source_id": spec.id, "created": 0, "filtered": 0, "status": "ok", "error": ""}
    if spec.collect is None:
        result["status"] = "skipped"
        result["error"] = "Connector has no automated collector"
        _update_source_stats(conn, spec.id, status="skipped", error=result["error"], added=0)
        _update_brand_run(conn, spec.id, brand.get("id"), status="skipped", error=result["error"], added=0)
        return result
    if spec.needs_credentials and not has_credential(spec.credential_key):
        result["status"] = "needs_credential"
        result["error"] = f"Missing credential: {spec.credential_key}"
        _update_source_stats(conn, spec.id, status="needs_credential", error=result["error"], added=0)
        _update_brand_run(conn, spec.id, brand.get("id"), status="needs_credential", error=result["error"], added=0)
        return result
    social = spec.id == "social_accounts"
    social_write_started = False

    def begin_social_write():
        nonlocal social_write_started
        conn.execute("SAVEPOINT social_batch")
        social_write_started = True

    try:
        # Give time-sensitive collectors the exact window represented by their
        # cadence. Search-engine freshness flags are only hints, so creator
        # providers also use this lower bound for a strict publication-time
        # check before a record can be persisted.
        cadence = (spec.cadence or "daily").lower()
        window = {
            "hourly": timedelta(hours=1),
            "weekly": timedelta(days=7),
        }.get(cadence, timedelta(days=1))
        lookback_days = brand.get("_collection_lookback_days")
        if lookback_days is not None:
            try:
                lookback_days = max(1, min(int(lookback_days), 30))
            except (TypeError, ValueError):
                lookback_days = None
        collector_brand = {
            **brand,
            "_collection_cadence": cadence,
            "_collection_since": (
                datetime.now(timezone.utc)
                - (timedelta(days=lookback_days) if lookback_days else window)
            ).replace(microsecond=0).isoformat(),
        }
        if social:
            payloads = spec.collect(conn, collector_brand, begin_write=begin_social_write)
        else:
            payloads = spec.collect(conn, collector_brand)
        if payloads is None:
            payloads = []
        created = 0
        for payload in payloads:
            payload.setdefault("source_id", spec.id)
            relevant, _reason = marketing_payload_relevance(payload, collector_brand)
            if not relevant:
                # Only explicit search/discovery rows without visible evidence
                # are rejected. Configured scopes and creator-specific gates
                # remain untouched to protect recall.
                result["filtered"] += 1
                continue
            # Ad records are de-duplicated in the unified stream, so retain a
            # daily lifecycle snapshot before the normal insert-if-new path.
            upsert_ad_observation(conn, payload)
            if insert_record_if_new(conn, payload) is not None:
                created += 1
        result["created"] = created
        if getattr(payloads, "on_persisted", None):
            payloads.on_persisted(conn)
        result["status"] = getattr(payloads, "status", "ok")
        if getattr(payloads, "retry_after", None):
            result["retry_after"] = payloads.retry_after
        # Keep a diagnostic for every configured listing in the sales review panel.
        error = getattr(payloads, "error", "")
        result["error"] = error if spec.id in ("amazon_reviews", "dtc_reviews") else error[:500]
        _update_source_stats(conn, spec.id, status=result["status"], error=result["error"], added=created)
        _update_brand_run(conn, spec.id, brand.get("id"), status=result["status"], error=result["error"], added=created)
        if social_write_started:
            conn.execute("RELEASE social_batch")
    except Exception as exc:  # surface, do not silently swallow
        if social_write_started:
            # Account timestamps and their posts must advance together.
            conn.execute("ROLLBACK TO social_batch")
            conn.execute("RELEASE social_batch")
            result["created"] = 0
        result["status"] = "error"
        result["error"] = str(exc)[:500]
        _update_source_stats(conn, spec.id, status="error", error=result["error"], added=0)
        _update_brand_run(conn, spec.id, brand.get("id"), status="error", error=result["error"], added=0)
    return result


def _update_source_stats(conn: sqlite3.Connection, source_id: str, *, status: str, error: str, added: int) -> None:
    conn.execute(
        """
        UPDATE sources
        SET last_collect_at = ?, last_status = ?, last_error = ?,
            item_count = item_count + ?
        WHERE id = ?
        """,
        (utc_now(), status, error, added, source_id),
    )


def _update_brand_run(conn: sqlite3.Connection, source_id: str, brand_id: str | None, *, status: str, error: str, added: int) -> None:
    if not brand_id:
        return
    conn.execute(
        """
        INSERT INTO source_brand_runs (source_id, brand_id, last_collect_at, last_status, last_error, item_count)
        VALUES (?, ?, ?, ?, ?, ?)
        ON CONFLICT(source_id, brand_id) DO UPDATE SET
            last_collect_at = excluded.last_collect_at,
            last_status = excluded.last_status,
            last_error = excluded.last_error,
            item_count = source_brand_runs.item_count + excluded.item_count
        """,
        (source_id, brand_id, utc_now(), status, error, added),
    )
