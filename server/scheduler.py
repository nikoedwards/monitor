"""Background scheduler: periodically run due collectors and web snapshots."""
from __future__ import annotations

import logging
import threading
import time
from datetime import datetime, timedelta, timezone

from .background_pressure import wait_for_capacity
from .browser_jobs import meta_retry_interval
from .config import (
    SCHEDULER_ENABLED,
    SCHEDULER_SECONDS,
    SCHEDULER_STARTUP_DELAY_SECONDS,
    WEB_SCHEDULER_SECONDS,
)
from .connectors.base import run_collector
from .connectors.registry import REGISTRY
from .connectors.reddit_schedule import next_reddit_collection
from .db import db
from .snapshot import SnapshotCaptureBusy
from .util import today

_started = False
logger = logging.getLogger(__name__)
# Browser-backed collectors and web snapshots share one slot on a 1 GiB host.
SCHEDULER_WORK_SLOT = threading.BoundedSemaphore(1)


def _cadence_delta(cadence: str) -> timedelta:
    value = (cadence or "daily").lower()
    if value == "hourly":
        return timedelta(hours=1)
    if value == "weekly":
        return timedelta(days=7)
    return timedelta(days=1)


def _collector_is_due(conn, source_id: str, brand_id: str, cadence: str, now: datetime) -> bool:
    if source_id == "social_accounts":
        from .connectors.social import social_next_collect_at
        return social_next_collect_at(conn, brand_id, now) <= now
    row = conn.execute(
        "SELECT last_collect_at, last_status, last_error FROM source_brand_runs WHERE source_id = ? AND brand_id = ?",
        (source_id, brand_id),
    ).fetchone()
    due_at = now
    try:
        if row and row["last_collect_at"]:
            last = datetime.fromisoformat(row["last_collect_at"].replace("Z", "+00:00"))
            if last.tzinfo is None:
                last = last.replace(tzinfo=timezone.utc)
            interval = _cadence_delta(cadence)
            if source_id == "meta_ads":
                interval = meta_retry_interval(row["last_status"], row["last_error"], interval)
            due_at = last + interval
    except (TypeError, ValueError):
        pass
    if source_id == "reddit_search":
        due_at = next_reddit_collection(conn, brand_id, due_at, now)
    return now >= due_at


def _run_due_collections(*, social_only: bool = False) -> None:
    with db() as conn:
        brands = [dict(r) for r in conn.execute("SELECT * FROM brands").fetchall()]
    if not brands:
        return
    for spec in REGISTRY:
        if spec.id in ("amazon_reviews", "dtc_reviews"):
            continue
        if (spec.id == "social_accounts") != social_only or spec.collect is None or spec.status != "ready":
            continue
        for brand in brands:
            wait_for_capacity()
            try:
                with db() as conn:
                    if not _collector_is_due(conn, spec.id, brand["id"], spec.cadence, datetime.now(timezone.utc)):
                        continue
                    if not SCHEDULER_WORK_SLOT.acquire(timeout=3 if social_only else 0):
                        continue
                    try:
                        run_collector(conn, spec, brand)
                    finally:
                        SCHEDULER_WORK_SLOT.release()
            except Exception:
                # run_collector already records errors per source; keep loop alive.
                logger.exception("Collector failed for %s / %s", spec.id, brand.get("id"))
                continue


def _run_due_sales() -> None:
    from .connectors.sales.runner import run_sales_collection

    with db() as conn:
        brands = [dict(r) for r in conn.execute("SELECT * FROM brands").fetchall()]
    for brand in brands:
        wait_for_capacity()
        # Only run when the brand has an active automated sales link due today.
        with db() as conn:
            due = conn.execute(
                """
                SELECT 1 FROM links
                WHERE brand_id = ? AND dimension = 'sales' AND status = 'active'
                      AND url IS NOT NULL AND url != ''
                      AND channel IN ('amazon', 'dtc', 'other_ecom')
                      AND (last_collect_at IS NULL OR substr(last_collect_at, 1, 10) < ?)
                LIMIT 1
                """,
                (brand["id"], today()),
            ).fetchone()
        if not due:
            continue
        try:
            if not SCHEDULER_WORK_SLOT.acquire(blocking=False):
                continue
            with db() as conn:
                try:
                    run_sales_collection(conn, brand)
                finally:
                    SCHEDULER_WORK_SLOT.release()
        except Exception:
            logger.exception("Sales collection failed for %s", brand.get("id"))
            continue


def _run_due_hiring() -> None:
    from .connectors.hiring.runner import run_hiring_collection, run_linkedin_people_collection

    with db() as conn:
        brands = [dict(r) for r in conn.execute("SELECT * FROM brands").fetchall()]
    for brand in brands:
        wait_for_capacity()
        with db() as conn:
            due_links = conn.execute(
                """
                SELECT platform FROM links
                WHERE brand_id = ? AND dimension = 'hiring' AND status = 'active'
                      AND url IS NOT NULL AND url != ''
                      AND lower(COALESCE(platform, '')) != 'boss'
                      AND lower(COALESCE(url, '')) NOT LIKE '%zhipin.com%'
                      AND (last_collect_at IS NULL OR substr(last_collect_at, 1, 10) < ?)
                """,
                (brand["id"], today()),
            ).fetchall()
            due_profile = conn.execute(
                """
                SELECT 1 FROM linkedin_profiles
                WHERE brand_id = ? AND monitor = 1 AND status = 'active'
                  AND (last_attempt_at IS NULL OR substr(last_attempt_at, 1, 10) < ?)
                LIMIT 1
                """,
                (brand["id"], today()),
            ).fetchone()
        if not due_links and not due_profile:
            continue
        platforms = {row["platform"] for row in due_links}
        if platforms - {"linkedin_people"}:
            try:
                if not SCHEDULER_WORK_SLOT.acquire(blocking=False):
                    continue
                with db() as conn:
                    try:
                        run_hiring_collection(conn, brand)
                    finally:
                        SCHEDULER_WORK_SLOT.release()
            except Exception:
                logger.exception("Hiring collection failed for %s", brand.get("id"))
        if "linkedin_people" in platforms or due_profile:
            try:
                if not SCHEDULER_WORK_SLOT.acquire(blocking=False):
                    continue
                with db() as conn:
                    try:
                        run_linkedin_people_collection(conn, brand)
                    finally:
                        SCHEDULER_WORK_SLOT.release()
            except Exception:
                logger.exception("LinkedIn people collection failed for %s", brand.get("id"))


def _run_due_market_share_snapshots() -> None:
    """Materialize today's market-share inputs after scheduled App collection."""
    from .domains.market_share import sync_market_share_snapshots

    try:
        with db() as conn:
            sync_market_share_snapshots(conn)
    except Exception:
        logger.exception("Market-share snapshot refresh failed")


def _run_due_web_snapshots() -> None:
    from datetime import datetime, timezone

    from .domains.web import capture_monitor, check_monitor, monitor_is_due

    with db() as conn:
        monitors = [
            dict(r)
            for r in conn.execute(
                "SELECT * FROM web_monitors WHERE status = 'active'",
            ).fetchall()
        ]
    now = datetime.now(timezone.utc)
    for monitor in monitors:
        try:
            with db() as conn:
                if monitor_is_due(monitor, "snapshot", now):
                    if not SCHEDULER_WORK_SLOT.acquire(blocking=False):
                        continue
                    try:
                        capture_monitor(conn, monitor)
                    finally:
                        SCHEDULER_WORK_SLOT.release()
                    # Drain at most one overdue browser job per cycle. The
                    # next poll gives the API and host time to recover.
                    break
                elif monitor_is_due(monitor, "check", now):
                    check_monitor(conn, monitor)
        except SnapshotCaptureBusy:
            logger.info("Skipping web snapshot while another capture is active for %s", monitor.get("id"))
            continue
        except Exception:
            logger.exception("Web monitor scheduler failed for %s", monitor.get("id"))
            continue


def _sales_review_loop() -> None:
    # These HTTP-only sources can sync while browser-backed collections are busy.
    from .connectors.registry import get_spec

    while True:
        try:
            with db() as conn:
                brands = [dict(row) for row in conn.execute("SELECT * FROM brands")]
            for source_id in ("dtc_reviews", "amazon_reviews"):
                spec = get_spec(source_id)
                for brand in brands:
                    wait_for_capacity()
                    try:
                        with db() as conn:
                            if _collector_is_due(conn, source_id, brand["id"], spec.cadence, datetime.now(timezone.utc)):
                                run_collector(conn, spec, brand)
                    except Exception:
                        logger.exception("Sales review collection failed for %s / %s", source_id, brand["id"])
        except Exception:
            logger.exception("Sales review scheduler cycle failed")
        time.sleep(min(300, max(60, SCHEDULER_SECONDS)))


def _social_loop() -> None:
    # A busy browser slot or interrupted transaction leaves accounts due. Scan
    # again soon without shortening an account's normal cadence or retry delay.
    while True:
        try:
            _run_due_collections(social_only=True)
        except Exception:
            logger.exception("Social scheduler cycle failed")
        time.sleep(min(300, max(60, SCHEDULER_SECONDS)))


def _collection_loop() -> None:
    while True:
        try:
            _run_due_collections()
            _run_due_sales()
            _run_due_hiring()
            wait_for_capacity()
            _run_due_market_share_snapshots()
        except Exception:
            logger.exception("Collection scheduler cycle failed")
        time.sleep(max(60, SCHEDULER_SECONDS))


def _web_snapshot_loop() -> None:
    """Poll webpage work independently so slow collectors cannot delay retries."""
    while True:
        try:
            wait_for_capacity()
            _run_due_web_snapshots()
        except Exception:
            logger.exception("Web snapshot scheduler cycle failed")
        time.sleep(max(30, WEB_SCHEDULER_SECONDS))


def _voice_summary_loop() -> None:
    from . import ai
    from .domains.content import prepare_voice_summaries

    while True:
        try:
            with db() as conn:
                brands = conn.execute("SELECT id FROM brands").fetchall() if ai.is_configured(conn) else []
            for brand in brands:
                wait_for_capacity()
                try:
                    with db() as conn:
                        prepare_voice_summaries(conn, brand["id"])
                except Exception:
                    logger.exception("Voice summary preparation failed for %s", brand["id"])
        except Exception:
            logger.exception("Voice summary scheduler cycle failed")
        time.sleep(max(60, min(SCHEDULER_SECONDS, 600)))


def _reddit_review_loop() -> None:
    from .reddit_review import review_batch

    while True:
        completed = 0
        try:
            wait_for_capacity()
            with db() as conn:
                completed = review_batch(conn)
        except Exception:
            logger.exception("Reddit brand relevance review failed")
        time.sleep(5 if completed >= 8 else 60)


def _prepare_dashboard_summaries(conn) -> None:
    from fastapi import HTTPException

    from . import ai
    from .domains.common import weekly_summary_window
    from .domains.content import VOC_SOURCE_CATALOG, marketing_overview_summary
    from .domains.creators import creators_report
    from .domains.hiring import analyze_hiring
    from .domains.insights import compare_strategy_summary, insights_summary, overview_summary
    from .domains.web import analyze_snapshots

    if not ai.is_configured(conn):
        return
    start, end = weekly_summary_window()
    window = dict(start_date=start, end_date=end, conn=conn)
    brands = conn.execute("SELECT id, is_competitor FROM brands ORDER BY is_primary DESC, name").fetchall()
    if not brands:
        return
    competitors = [row["id"] for row in brands if row["is_competitor"]]
    sources = ",".join(item["key"] for item in VOC_SOURCE_CATALOG)
    tasks = [(compare_strategy_summary, {})]
    for brand in brands:
        brand_id = brand["id"]
        market_ids = list(dict.fromkeys([brand_id, *competitors]))[:12]
        tasks.extend([
            (overview_summary, dict(brand_id=brand_id, market_brand_ids=",".join(market_ids))),
            (marketing_overview_summary, dict(brand_id=brand_id)),
            (insights_summary, dict(brand_id=brand_id, dimension="voc", sources=sources)),
        ])
        for channel in ("community", "social", "media", "creators"):
            tasks.append((insights_summary, dict(brand_id=brand_id, dimension="marketing", channel=channel)))
        tasks.extend([
            (analyze_hiring, dict(brand_id=brand_id)),
            (analyze_snapshots, dict(brand_id=brand_id, prepared=True)),
            (creators_report, dict(brand_id=brand_id)),
        ])

    for read, scope in tasks:
        wait_for_capacity()
        if weekly_summary_window()[1] != end:
            break
        try:
            if read is creators_report:
                read(**window, **scope)
                continue
            # Share the page's job and keep one worker free for manual requests.
            params = {**window, **scope, "background": True}
            state = read(**params, cached_only=True)
            running = state.get("generation", {}).get("status") == "running"
            if not running:
                if (state.get("mode") or state.get("summary")) and not (
                    state.get("summary_notice") or state.get("analysis_status") == "fallback"
                ):
                    continue
                state = read(**params, refresh=True)
            while state.get("generation", {}).get("status") == "running":
                time.sleep(3)
                state = read(**params, cached_only=True)
        except HTTPException as exc:
            # Empty hiring, creator and snapshot windows can gain data later today.
            if exc.status_code != 400:
                logger.exception("Weekly summary failed: %s %s", read.__name__, scope)
        except Exception:
            logger.exception("Weekly summary failed: %s %s", read.__name__, scope)


def _dashboard_summary_loop() -> None:
    while True:
        try:
            with db() as conn:
                _prepare_dashboard_summaries(conn)
        except Exception:
            logger.exception("Dashboard summary scheduler cycle failed")
        time.sleep(max(60, min(SCHEDULER_SECONDS, 600)))


def start_scheduler() -> None:
    global _started
    if _started or not SCHEDULER_ENABLED:
        return
    _started = True
    def delayed_target(target, name):
        delay = SCHEDULER_STARTUP_DELAY_SECONDS
        # Frequent releases must still let the small, resumable Reddit queue advance.
        if target in (_reddit_review_loop, review_loop):
            delay = min(delay, 5)
        elif delay > 0:
            # Separate independent heavy readers from the first collection burst.
            delay += {_sales_review_loop: 15, _voice_summary_loop: 30,
                       _dashboard_summary_loop: 60}.get(target, 0)
        if delay > 0:
            logger.warning(
                "Scheduler %s held for %ss after startup",
                name,
                delay,
            )
            time.sleep(delay)
        target()

    from .creator_brand_review import review_loop
    for target, name in (
        (review_loop, "monitor-creator-review"),
        (_social_loop, "monitor-social"),
        (_collection_loop, "monitor-collections"),
        (_sales_review_loop, "monitor-sales-reviews"),
        (_web_snapshot_loop, "monitor-web-snapshots"),
        (_voice_summary_loop, "monitor-voice-summaries"),
        (_reddit_review_loop, "monitor-reddit-review"),
        (_dashboard_summary_loop, "monitor-weekly-summaries"),
    ):
        threading.Thread(
            target=delayed_target, args=(target, name), name=name, daemon=True,
        ).start()
