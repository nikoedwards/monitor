"""Web snapshot monitoring: capture, offline archives, and visual analysis."""
from __future__ import annotations

import base64
import json
import logging
import re
import shutil
import sqlite3
import threading
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from statistics import mean
from urllib.parse import urlparse

from fastapi import APIRouter, Depends, HTTPException, Request, Response
from fastapi.responses import FileResponse
from fastapi.staticfiles import StaticFiles
from starlette.staticfiles import NotModifiedResponse
from PIL import Image

from .. import ai
from ..analysis_jobs import analysis_job
from ..config import DEFAULT_CRAWL_LIMIT, SNAPSHOT_DIR
from ..fetchers import FetchError, fetch_page
from ..schemas import WebMonitorIn, WebMonitorUpdate
from ..snapshot_previews import PREVIEW_WIDTHS, delete_screenshot, ensure_preview
from ..snapshot_consent import visual_exclusion
from ..snapshot import (
    ARCHIVE_REPLAY_VERSION,
    analyze_change,
    capture_artifacts,
    compare_visuals,
    SnapshotCaptureError,
    SnapshotCaptureBusy,
    SnapshotResourceDeferred,
    text_hash,
    visual_comparison_image,
)
from ..util import (
    canonical_url,
    clean_external_link,
    clean_text,
    host_key,
    is_html_like_url,
    new_id,
    normalize_url,
    today,
    utc_now,
)
from .common import get_conn
from ..db import db

router = APIRouter(prefix="/api/web", tags=["web"])
logger = logging.getLogger(__name__)
_CAPTURE_RUN_SLOT = threading.Lock()
_MANUAL_QUEUE_LOCK = threading.Lock()
_MANUAL_CAPTURE_LIMIT = 32
_manual_pending: dict[str, None] = {}
_manual_active: str | None = None
_manual_worker_running = False

DEFAULT_INTERVAL_MINUTES = 1440
VISUAL_CHANGE_THRESHOLD = 0.025
TEXT_CHANGE_THRESHOLD = 0.15
WEB_ANALYSIS_VERSION = 3
SNAPSHOT_RETRY_DELAYS_MINUTES = (10, 30, 60, 180)
SNAPSHOT_RESOURCE_RETRY_MINUTES = SNAPSHOT_RETRY_DELAYS_MINUTES[0]
SNAPSHOT_RECOVERY_RETRY_MINUTES = 360
SNAPSHOT_CIRCUIT_BREAKER_AFTER = 8
SNAPSHOT_CIRCUIT_BREAKER_MINUTES = 1440
SNAPSHOT_CIRCUIT_PROBE_MINUTES = 60
SHARED_CAPTURE_REUSE_MINUTES = 30
# Retain legacy failure records on disk for diagnosis, but keep them out of
# successful-snapshot timelines, statistics, and window-function baselines.
_VALID_CAPTURE_SQL = """CASE
    WHEN raw_json IS NULL OR raw_json = '' THEN 1
    WHEN json_valid(raw_json) THEN
        json_type(raw_json) = 'object'
        AND COALESCE(json_extract(raw_json, '$.error'), '') = ''
        AND COALESCE(json_extract(raw_json, '$.method'), '') != 'raster_fallback'
    ELSE 0 END"""
_RATE_LIMIT_ERROR_RE = re.compile(r"(?:\b429\b|too many requests|rate.?limit|local_rate_limited)", re.IGNORECASE)
_BROWSER_FALLBACK_NETWORK_ERRORS = (
    "timed out",
    "timeout",
    "connection reset",
    "connection aborted",
    "remote end closed",
    "temporarily unavailable",
    "temporary failure in name resolution",
    "name or service not known",
)


def _failed_capture_metadata(raw_json: str | None) -> bool:
    """Recognize legacy error images, including ones copied by another monitor."""
    try:
        meta = json.loads(raw_json or "{}")
    except (TypeError, ValueError):
        return True
    return not isinstance(meta, dict) or bool(meta.get("error")) or meta.get("method") == "raster_fallback"


def _latest_valid_snapshot(conn: sqlite3.Connection, monitor_id: str, page_key: str):
    for row in conn.execute(
        "SELECT * FROM web_snapshots WHERE monitor_id = ? AND page_key = ? ORDER BY created_at DESC",
        (monitor_id, page_key),
    ):
        if not _failed_capture_metadata(dict(row).get("raw_json")):
            return row
    return None


def _parse_datetime(value: str | None) -> datetime | None:
    if not value:
        return None
    try:
        parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        return None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    return parsed.astimezone(timezone.utc)


def _parse_date(value: str | None, fallback: date) -> date:
    if not value:
        return fallback
    try:
        return date.fromisoformat(value)
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=f"无效日期：{value}") from exc


def _resolve_window(days: int = 30, start_date: str | None = None, end_date: str | None = None) -> tuple[str, str]:
    end = _parse_date(end_date, datetime.now(timezone.utc).date())
    start = _parse_date(start_date, end - timedelta(days=max(days - 1, 0)))
    if start > end:
        raise HTTPException(status_code=422, detail="开始日期不能晚于结束日期")
    return start.isoformat(), end.isoformat()


def _interval_minutes(monitor: dict, kind: str) -> int:
    field = "check_interval_minutes" if kind == "check" else "snapshot_interval_minutes"
    try:
        return max(60, min(int(monitor.get(field) or DEFAULT_INTERVAL_MINUTES), 43200))
    except (TypeError, ValueError):
        return DEFAULT_INTERVAL_MINUTES


def _rate_limit_circuit_active(monitor: dict) -> bool:
    try:
        failures = max(0, int(monitor.get("snapshot_retry_count") or 0))
    except (TypeError, ValueError):
        failures = 0
    return (
        monitor.get("last_status") == "error"
        and failures > SNAPSHOT_CIRCUIT_BREAKER_AFTER
        and bool(_RATE_LIMIT_ERROR_RE.search(monitor.get("last_error") or ""))
    )


def next_run_at(monitor: dict, kind: str) -> datetime:
    if kind == "snapshot" and monitor.get("last_status") in {"error", "deferred"}:
        retry_at = _parse_datetime(monitor.get("next_snapshot_retry_at"))
        if retry_at:
            return retry_at
    if kind == "check" and _rate_limit_circuit_active(monitor):
        base = (
            _parse_datetime(monitor.get("last_check_at"))
            or _parse_datetime(monitor.get("last_snapshot_attempt_at"))
            or _parse_datetime(monitor.get("created_at"))
            or datetime.now(timezone.utc)
        )
        return base + timedelta(minutes=SNAPSHOT_CIRCUIT_PROBE_MINUTES)
    last_field = "last_check_at" if kind == "check" else "last_snapshot_at"
    last_value = monitor.get(last_field)
    if kind == "check" and not last_value:
        last_value = monitor.get("last_snapshot_at")
    base = _parse_datetime(last_value) or _parse_datetime(monitor.get("created_at")) or datetime.now(timezone.utc)
    return base + timedelta(minutes=_interval_minutes(monitor, kind))


def monitor_is_due(monitor: dict, kind: str, now: datetime | None = None) -> bool:
    if monitor.get("status") != "active":
        return False
    return next_run_at(monitor, kind) <= (now or datetime.now(timezone.utc))


def snapshot_to_dict(row: sqlite3.Row | dict) -> dict:
    item = dict(row)
    item["changes"] = json.loads(item.pop("changes_json", None) or "[]")
    item["visual_regions"] = json.loads(item.pop("visual_regions_json", None) or "[]")
    raw = json.loads(item.pop("raw_json", None) or "{}")
    previous_meta = json.loads(item.pop("_previous_raw_json", None) or "{}")
    reason = raw.get("visual_exclusion")
    if item.get("_previous_snapshot_id") and not reason and float(item.get("visual_change_score") or 0) >= VISUAL_CHANGE_THRESHOLD:
        reason = visual_exclusion(
            SNAPSHOT_DIR, {"meta": raw, "text_excerpt": item.get("text_excerpt"), "screenshot_path": item.get("screenshot_path")},
            {"meta": previous_meta, "text_excerpt": item.get("_previous_text_excerpt"),
             "screenshot_path": item.get("_previous_screenshot_path")},
        )
    if reason:
        item.update(visual_exclusion=reason, visual_change_score=None, visual_change_ratio=None, visual_regions=[])
    if raw.get("text_exclusion"):
        item.update(text_exclusion=raw["text_exclusion"], change_score=None, changes=[])
    item["capture_method"] = raw.get("method")
    item["archive_self_contained"] = bool((raw.get("archive") or {}).get("self_contained"))
    item["screenshot_url"] = f"/snapshots/{item['screenshot_path']}" if item.get("screenshot_path") else ""
    item["preview_url"] = f"/api/web/snapshots/{item['id']}/preview" if item["screenshot_url"] else ""
    item["archive_url"] = (
        f"/snapshots/{item['html_path']}?v={ARCHIVE_REPLAY_VERSION}" if item.get("html_path") else ""
    )
    item["page_path"] = urlparse(item.get("final_url") or item.get("url") or "").path or "/"
    item["effective_change_score"] = _effective_score(item)
    item["has_meaningful_change"] = _has_meaningful_change(item)
    return item


def _refresh_snapshot_text_analysis(item: dict) -> dict:
    """Re-evaluate stored evidence so old snapshots benefit from diff fixes."""
    previous_id = item.pop("_previous_snapshot_id", None)
    previous_title = item.pop("_previous_title", None)
    previous_text = item.pop("_previous_text_excerpt", None)
    previous_hash = item.pop("_previous_text_hash", None)
    previous_screenshot = item.pop("_previous_screenshot_path", None)
    previous_created_at = item.pop("_previous_created_at", None)

    item["previous_snapshot_id"] = previous_id
    item["previous_created_at"] = previous_created_at
    item["comparison_url"] = (
        f"/api/web/snapshots/{item['id']}/comparison" + ("?full=true" if item.get("visual_exclusion") else "")
        if previous_id and previous_screenshot and item.get("screenshot_path")
        else ""
    )
    if previous_id and not item.get("text_exclusion"):
        text_score, summary, changes = analyze_change(
            {
                "title": item.get("title") or "",
                "text": item.get("text_excerpt") or "",
                "text_hash": item.get("text_hash") or "",
            },
            {
                "title": previous_title or "",
                "text_excerpt": previous_text or "",
                "text_hash": previous_hash or "",
            },
        )
        visual_score = float(item.get("visual_change_score") or 0)
        if item.get("visual_exclusion"):
            summary += f" {item['visual_exclusion']}，本次仅比较文字。"
        elif visual_score >= VISUAL_CHANGE_THRESHOLD:
            summary += f" 视觉变化约 {visual_score * 100:.0f}%。"
        elif text_score >= TEXT_CHANGE_THRESHOLD:
            summary += " 截图视觉变化较小，主要差异来自文本。"
        item["change_score"] = text_score
        item["summary"] = summary
        item["changes"] = changes
        item["effective_change_score"] = _effective_score(item)
        item["has_meaningful_change"] = _has_meaningful_change(item)
    return item


def _effective_score(snapshot: dict) -> float:
    return round(max(float(snapshot.get("change_score") or 0), float(snapshot.get("visual_change_score") or 0)), 4)


_OFFER_AMOUNT = re.compile(r"[$€£¥]\s*\d+(?:[.,]\d+)?|\d+(?:[.,]\d+)?\s*%")


def _replaced_offer(changes: list[dict]) -> bool:
    # Require amounts on both sides. A disappearing banner isn't a new deal.
    amounts = {"added": set(), "removed": set()}
    for change in changes:
        kind = change.get("type")
        if kind in amounts:
            amounts[kind].update(value.replace(" ", "") for value in _OFFER_AMOUNT.findall(change.get("text") or ""))
    old, new = amounts["removed"], amounts["added"]
    return bool(old - new and new - old)


def _has_meaningful_change(snapshot: dict) -> bool:
    return (
        float(snapshot.get("visual_change_score") or 0) >= VISUAL_CHANGE_THRESHOLD
        or float(snapshot.get("change_score") or 0) >= TEXT_CHANGE_THRESHOLD
        or (bool(snapshot.get("visual_exclusion")) and _replaced_offer(snapshot.get("changes") or []))
    )


def monitor_to_dict(conn: sqlite3.Connection, row: sqlite3.Row) -> dict:
    monitor = dict(row)
    last = conn.execute(
        f"SELECT COUNT(*) AS c, MAX(snapshot_date) AS d FROM web_snapshots WHERE monitor_id = ? AND ({_VALID_CAPTURE_SQL})",
        (monitor["id"],),
    ).fetchone()
    monitor["snapshot_count"] = last["c"]
    monitor["latest_snapshot_date"] = last["d"]
    if monitor.get("status") == "active":
        now = datetime.now(timezone.utc)
        next_check = next_run_at(monitor, "check")
        next_snapshot = next_run_at(monitor, "snapshot")
        monitor["next_check_at"] = next_check.isoformat()
        monitor["next_snapshot_at"] = next_snapshot.isoformat()
        monitor["seconds_until_check"] = max(0, int((next_check - now).total_seconds()))
        monitor["seconds_until_snapshot"] = max(0, int((next_snapshot - now).total_seconds()))
    else:
        monitor["next_check_at"] = None
        monitor["next_snapshot_at"] = None
        monitor["seconds_until_check"] = None
        monitor["seconds_until_snapshot"] = None
    return monitor


def _snapshot_retry_at(failure_count: int, now: datetime | None = None) -> datetime:
    if failure_count > SNAPSHOT_CIRCUIT_BREAKER_AFTER:
        delay = SNAPSHOT_CIRCUIT_BREAKER_MINUTES
    elif failure_count <= len(SNAPSHOT_RETRY_DELAYS_MINUTES):
        delay = SNAPSHOT_RETRY_DELAYS_MINUTES[max(0, failure_count - 1)]
    else:
        delay = SNAPSHOT_RECOVERY_RETRY_MINUTES
    return (now or datetime.now(timezone.utc)) + timedelta(minutes=delay)


def _should_use_browser_after_fetch_error(error: str) -> bool:
    normalized = (error or "").casefold()
    match = re.search(r"http error\s+(\d{3})", normalized)
    if match:
        status = int(match.group(1))
        return status in {401, 403, 407, 408, 425, 429} or status >= 500
    return any(token in normalized for token in _BROWSER_FALLBACK_NETWORK_ERRORS)


def _discover_pages(start_url: str, limit: int) -> list[str]:
    limit = max(1, min(limit or DEFAULT_CRAWL_LIMIT, 60))
    start = canonical_url(start_url) or normalize_url(start_url)
    root_host = host_key(start)
    queue, seen, discovered = [start], {start}, []
    while queue and len(discovered) < limit:
        current = queue.pop(0)
        discovered.append(current)
        try:
            page = fetch_page(current)
        except FetchError:
            continue
        for href in page.get("anchors", []):
            candidate = clean_external_link(page.get("final_url") or current, href)
            if (
                candidate
                and host_key(candidate) == root_host
                and is_html_like_url(candidate)
                and candidate not in seen
                and len(seen) < limit
            ):
                seen.add(candidate)
                queue.append(candidate)
    return discovered[:limit]


def _reuse_recent_shared_capture(
    conn: sqlite3.Connection,
    monitor: dict,
    url: str,
    base_name: str,
) -> tuple[str, str, dict, dict, str] | None:
    """Clone a very recent capture of the same URL from another monitor.

    Duplicate monitors commonly run together and otherwise make the same site
    receive several expensive browser visits from one production egress address.
    Copying the files keeps snapshot deletion independent while coalescing the
    external request that can trigger per-IP rate limits.
    """
    page_key = canonical_url(url)
    if not page_key:
        return None
    cutoff = (datetime.now(timezone.utc) - timedelta(minutes=SHARED_CAPTURE_REUSE_MINUTES)).isoformat()
    candidates = conn.execute(
        """
        SELECT * FROM web_snapshots
        WHERE monitor_id != ? AND page_key = ? AND created_at >= ?
          AND screenshot_path IS NOT NULL AND screenshot_path != ''
          AND html_path IS NOT NULL AND html_path != ''
        ORDER BY created_at DESC
        LIMIT 5
        """,
        (monitor["id"], page_key, cutoff),
    ).fetchall()
    root = SNAPSHOT_DIR.resolve()
    for candidate_row in candidates:
        candidate = dict(candidate_row)
        if _failed_capture_metadata(candidate.get("raw_json")):
            continue
        screenshot_source = (SNAPSHOT_DIR / Path(candidate["screenshot_path"]).name).resolve()
        archive_source = (SNAPSHOT_DIR / Path(candidate["html_path"]).name).resolve()
        if (
            screenshot_source.parent != root
            or archive_source.parent != root
            or not screenshot_source.is_file()
            or not archive_source.is_file()
        ):
            continue
        screenshot_name = f"{base_name}{screenshot_source.suffix or '.png'}"
        archive_name = f"{base_name}{archive_source.suffix or '.html'}"
        screenshot_target = SNAPSHOT_DIR / screenshot_name
        archive_target = SNAPSHOT_DIR / archive_name
        SNAPSHOT_DIR.mkdir(parents=True, exist_ok=True)
        try:
            shutil.copy2(screenshot_source, screenshot_target)
            shutil.copy2(archive_source, archive_target)
        except OSError:
            screenshot_target.unlink(missing_ok=True)
            archive_target.unlink(missing_ok=True)
            continue
        try:
            capture_meta = json.loads(candidate.get("raw_json") or "{}")
        except (TypeError, ValueError):
            capture_meta = {}
        capture_meta["method"] = "shared_recent_capture"
        # Exclusion belongs to the source monitor's comparison, not the image.
        capture_meta.pop("visual_exclusion", None)
        capture_meta.pop("text_exclusion", None)
        capture_meta.pop("offer_replaced", None)
        capture_meta["shared_source_snapshot_id"] = candidate["id"]
        archive_meta = capture_meta.setdefault("archive", {})
        archive_meta["archive_size"] = archive_target.stat().st_size
        page = {
            "final_url": candidate.get("final_url") or candidate.get("url") or url,
            "title": candidate.get("title") or host_key(url) or url,
            "text": candidate.get("text_excerpt") or "",
        }
        return screenshot_name, archive_name, capture_meta, page, candidate.get("text_hash") or ""
    return None


def compare_capture(current, previous, capture_meta, screenshot, *, stored_visual=None):
    """Use the same evidence rules for live and historical comparisons."""
    text_score, summary, changes = analyze_change(current, previous)
    reason = visual_exclusion(
        SNAPSHOT_DIR, {"meta": capture_meta, "text_excerpt": current["text"], "screenshot_path": screenshot},
        {"meta": json.loads(previous.get("raw_json") or "{}"), "text_excerpt": previous.get("text_excerpt"),
         "screenshot_path": previous.get("screenshot_path")},
    ) if previous else ""
    visual = {} if reason else compare_visuals(screenshot, previous.get("screenshot_path") if previous else None)
    if previous and not reason and not visual.get("available") and stored_visual is not None:
        # Missing historical files are not evidence of a zero pixel diff.
        visual = stored_visual
    if (visual.get("possible_missing_media") and visual.get("score", 0) >= VISUAL_CHANGE_THRESHOLD
            and text_score < .02 and not changes):
        reason = "多处图片区域空白，可能尚未加载"
    if reason:
        capture_meta["visual_exclusion"] = reason
        lengths = [len((v or "").strip()[:20000]) for v in (current["text"], previous.get("text_excerpt"))]
        if max(lengths) >= 1000 and min(lengths) < max(lengths) * .05:
            capture_meta["text_exclusion"] = "一侧正文几乎为空"
            return None, f"{reason}，且一侧正文几乎为空，本次不计入变化。", [], {}
        if _replaced_offer(changes):
            capture_meta["offer_replaced"] = True
        summary += f" {reason}，本次仅比较文字。"
        visual = {}
    if visual.get("available"):
        if visual.get("score", 0) >= VISUAL_CHANGE_THRESHOLD:
            summary += f" 视觉变化约 {visual['score'] * 100:.0f}%。"
        elif text_score >= TEXT_CHANGE_THRESHOLD:
            summary += " 截图视觉变化较小，主要差异来自文本。"
    return text_score, summary, changes, visual


def _capture_one(conn: sqlite3.Connection, monitor: dict, url: str, *, wait_for_browser: bool = False) -> dict:
    base_name = f"{monitor['id']}_{new_id()[:8]}"
    shared = _reuse_recent_shared_capture(conn, monitor, url, base_name)
    shared_text_hash = ""
    if shared:
        screenshot, archive, capture_meta, page, shared_text_hash = shared
    else:
        prefetch_error = ""
        try:
            page = fetch_page(url)
        except FetchError as exc:
            prefetch_error = str(exc)
            if not _should_use_browser_after_fetch_error(prefetch_error):
                raise
            page = {
                "final_url": url,
                "title": host_key(url) or url,
                "text": "",
                "html": "",
            }
        screenshot, archive, capture_meta = capture_artifacts(
            page.get("final_url") or url,
            page.get("title", ""),
            page.get("text", ""),
            page.get("html", ""),
            base_name,
            prefetch_error=prefetch_error,
            wait_for_browser=wait_for_browser,
        )
        if _failed_capture_metadata(json.dumps(capture_meta)):
            raise SnapshotCaptureError(capture_meta.get("error") or "截图引擎未生成真实网页截图")
        rendered_page = capture_meta.pop("page", {}) or {}
        capture_meta["consent_guard"] = True
        page["final_url"] = rendered_page.get("final_url") or page.get("final_url") or url
        page["title"] = rendered_page.get("title") or page.get("title") or host_key(url) or url
        page["text"] = (rendered_page.get("text") or page.get("text") or "").strip()
    key = canonical_url(page.get("final_url") or url)
    previous_row = _latest_valid_snapshot(conn, monitor["id"], key)
    previous = dict(previous_row) if previous_row else None
    current = {
        "title": page.get("title"),
        "text": page.get("text"),
        "text_hash": shared_text_hash or text_hash(page.get("text", "")),
    }
    text_score, summary, changes, visual = compare_capture(current, previous, capture_meta, screenshot)
    capture_meta["comparison_version"] = WEB_ANALYSIS_VERSION
    archive_size = int((capture_meta.get("archive") or {}).get("archive_size") or 0)
    try:
        ensure_preview(SNAPSHOT_DIR / screenshot, PREVIEW_WIDTHS[0])
    except (OSError, ValueError, Image.DecompressionBombError) as exc:
        logger.warning("Could not prepare timeline preview for %s: %s", screenshot, exc)
    snapshot_id = new_id()
    conn.execute(
        """
        INSERT INTO web_snapshots (id, monitor_id, brand_id, snapshot_date, url, page_key,
            final_url, title, screenshot_path, html_path, archive_size, text_hash, text_excerpt,
            change_score, visual_change_score, visual_change_ratio, visual_regions_json, summary,
            changes_json, raw_json, created_at)
        VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        """,
        (
            snapshot_id, monitor["id"], monitor.get("brand_id"), today(), url, key,
            page.get("final_url"), page.get("title"), screenshot, archive, archive_size,
            current["text_hash"], (page.get("text") or "")[:20000], text_score,
            visual.get("score") or 0, visual.get("ratio") or 0,
            json.dumps(visual.get("regions") or [], ensure_ascii=False), summary,
            json.dumps(changes, ensure_ascii=False), json.dumps(capture_meta, ensure_ascii=False), utc_now(),
        ),
    )
    return snapshot_to_dict(conn.execute("SELECT * FROM web_snapshots WHERE id = ?", (snapshot_id,)).fetchone())


def capture_monitor(conn: sqlite3.Connection, monitor: dict, *, queued: bool = False) -> list[dict]:
    # Serialize the full pipeline, including HTML prefetch, file cloning and
    # decoding the screenshots for comparison after the browser has exited.
    if not _CAPTURE_RUN_SLOT.acquire(blocking=queued):
        raise SnapshotCaptureBusy("正在生成其他网页快照，请稍后重试")
    try:
        return _capture_monitor_pages(conn, monitor, wait_for_browser=queued)
    finally:
        _CAPTURE_RUN_SLOT.release()


def _capture_monitor_pages(conn: sqlite3.Connection, monitor: dict, *, wait_for_browser: bool) -> list[dict]:
    urls = (
        _discover_pages(monitor["url"], monitor.get("crawl_limit") or DEFAULT_CRAWL_LIMIT)
        if monitor.get("scope") == "domain"
        else [monitor["url"]]
    )
    snapshots, errors = [], []
    resource_deferred = False
    for url in urls:
        try:
            snapshots.append(_capture_one(conn, monitor, url, wait_for_browser=wait_for_browser))
        except SnapshotCaptureBusy:
            raise
        except SnapshotResourceDeferred as exc:
            errors.append(str(exc))
            resource_deferred = True
            break
        except FetchError as exc:
            errors.append(str(exc))
        except Exception as exc:
            errors.append(f"{url}: {exc}")
    top_change = max(((item.get("effective_change_score") or 0, item.get("summary") or "") for item in snapshots), default=(0, ""))
    attempted_at = datetime.now(timezone.utc)
    now = attempted_at.isoformat()
    if snapshots:
        conn.execute(
            """
            UPDATE web_monitors
            SET last_check_at = ?, last_snapshot_at = ?, last_change_score = ?,
                last_change_summary = ?, last_status = 'ok', last_error = ?,
                snapshot_retry_count = 0, next_snapshot_retry_at = NULL,
                last_snapshot_attempt_at = ?, updated_at = ?
            WHERE id = ?
            """,
            (now, now, top_change[0], top_change[1], "; ".join(errors)[:500], now, now, monitor["id"]),
        )
    else:
        failure_count = max(0, int(monitor.get("snapshot_retry_count") or 0))
        if resource_deferred:
            retry_at = attempted_at + timedelta(minutes=SNAPSHOT_RESOURCE_RETRY_MINUTES)
        else:
            failure_count += 1
            retry_at = _snapshot_retry_at(failure_count, attempted_at)
        conn.execute(
            """
            UPDATE web_monitors
            SET last_check_at = ?, last_status = ?, last_error = ?,
                snapshot_retry_count = ?, next_snapshot_retry_at = ?,
                last_snapshot_attempt_at = ?, updated_at = ?
            WHERE id = ?
            """,
            (now, "deferred" if resource_deferred else "error", "; ".join(errors)[:500],
             failure_count, retry_at.isoformat(), now, now, monitor["id"]),
        )
    return snapshots


def _capture_monitor_background() -> None:
    """Drain coalesced requests in order with one background worker."""
    global _manual_active, _manual_worker_running
    while True:
        with _MANUAL_QUEUE_LOCK:
            if not _manual_pending:
                _manual_worker_running = False
                return
            monitor_id = next(iter(_manual_pending))
            del _manual_pending[monitor_id]
            _manual_active = monitor_id
        try:
            with db() as conn:
                row = conn.execute("SELECT * FROM web_monitors WHERE id = ?", (monitor_id,)).fetchone()
                if row:
                    capture_monitor(conn, dict(row), queued=True)
        except Exception:
            logger.exception("Background web snapshot failed for %s", monitor_id)
        finally:
            with _MANUAL_QUEUE_LOCK:
                _manual_active = None


def _queue_capture(monitor: dict) -> None:
    global _manual_worker_running
    monitor_id = monitor["id"]
    with _MANUAL_QUEUE_LOCK:
        if monitor_id == _manual_active or monitor_id in _manual_pending:
            return
        if len(_manual_pending) >= _MANUAL_CAPTURE_LIMIT:
            raise HTTPException(status_code=429, detail="截图队列已满，请稍后重试", headers={"Retry-After": "30"})
        _manual_pending[monitor_id] = None
        if not _manual_worker_running:
            thread = threading.Thread(target=_capture_monitor_background, name="web-snapshot-queue", daemon=True)
            try:
                thread.start()
            except RuntimeError:
                del _manual_pending[monitor_id]
                raise
            _manual_worker_running = True


def check_monitor(conn: sqlite3.Connection, monitor: dict) -> dict:
    urls = (
        _discover_pages(monitor["url"], monitor.get("crawl_limit") or DEFAULT_CRAWL_LIMIT)
        if monitor.get("scope") == "domain"
        else [monitor["url"]]
    )
    checked = 0
    changed = 0
    max_score = 0.0
    errors: list[str] = []
    for url in urls:
        try:
            page = fetch_page(url)
            key = canonical_url(page.get("final_url") or url)
            previous = _latest_valid_snapshot(conn, monitor["id"], key)
            current = {
                "title": page.get("title"),
                "text": page.get("text"),
                "text_hash": text_hash(page.get("text", "")),
            }
            score, _summary, changes = analyze_change(current, dict(previous) if previous else None)
            checked += 1
            max_score = max(max_score, score)
            if score >= 0.02 or changes:
                changed += 1
        except FetchError as exc:
            errors.append(str(exc))
    if changed:
        summary = f"{changed} 个页面相对最近快照发生变化"
    elif checked:
        summary = "未发现相对最近快照的可见文本变化"
    else:
        summary = "页面检查失败"
    now = utc_now()
    conn.execute(
        """
        UPDATE web_monitors
        SET last_check_at = ?, last_change_score = ?, last_change_summary = ?,
            last_status = CASE WHEN last_status = 'deferred' THEN last_status ELSE ? END,
            last_error = CASE WHEN last_status = 'deferred' THEN last_error ELSE ? END, updated_at = ?
        WHERE id = ?
        """,
        (now, max_score, summary, "ok" if checked else "error", "; ".join(errors)[:500], now, monitor["id"]),
    )
    return {"checked": checked, "changed": changed, "change_score": max_score, "summary": summary}


_SNAPSHOT_QUERY_LIMIT = 1000


def _query_snapshots(
    conn: sqlite3.Connection,
    start: str,
    end: str,
    brand_id: str | None = None,
    monitor_id: str | None = None,
    descending: bool = True,
    limit: int = _SNAPSHOT_QUERY_LIMIT,
    *, ids_only: bool = False,
) -> list[dict]:
    source_clauses = [f"({_VALID_CAPTURE_SQL})"]
    source_params: list = []
    if brand_id:
        source_clauses.append("ws.brand_id = ?")
        source_params.append(brand_id)
    if monitor_id:
        source_clauses.append("ws.monitor_id = ?")
        source_params.append(monitor_id)
    source_where = f"WHERE {' AND '.join(source_clauses)}" if source_clauses else ""
    order = "DESC" if descending else "ASC"
    if ids_only:
        return [dict(row) for row in conn.execute(
            f"SELECT ws.id FROM web_snapshots AS ws {source_where} AND snapshot_date BETWEEN ? AND ? "
            f"ORDER BY snapshot_date {order}, created_at {order}, id {order} LIMIT ?",
            [*source_params, start, end, limit],
        )]
    rows = conn.execute(
        f"""
        WITH ordered AS (
            SELECT ws.*,
                LAG(ws.id) OVER snapshot_order AS _previous_snapshot_id,
                LAG(ws.title) OVER snapshot_order AS _previous_title,
                LAG(ws.text_excerpt) OVER snapshot_order AS _previous_text_excerpt,
                LAG(ws.text_hash) OVER snapshot_order AS _previous_text_hash,
                LAG(ws.raw_json) OVER snapshot_order AS _previous_raw_json,
                LAG(ws.screenshot_path) OVER snapshot_order AS _previous_screenshot_path,
                LAG(ws.created_at) OVER snapshot_order AS _previous_created_at
            FROM web_snapshots AS ws
            {source_where}
            WINDOW snapshot_order AS (
                PARTITION BY ws.monitor_id, ws.page_key
                ORDER BY ws.created_at ASC, ws.id ASC
            )
        )
        SELECT * FROM ordered
        WHERE snapshot_date >= ? AND snapshot_date <= ?
        ORDER BY snapshot_date {order}, created_at {order}, id {order}
        LIMIT ?
        """,
        [*source_params, start, end, limit],
    ).fetchall()
    return [_refresh_snapshot_text_analysis(snapshot_to_dict(row)) for row in rows]


def _period_stats(snapshots: list[dict], start: str, end: str) -> dict:
    start_day, end_day = date.fromisoformat(start), date.fromisoformat(end)
    range_days = (end_day - start_day).days + 1
    changed = [snapshot for snapshot in snapshots if _has_meaningful_change(snapshot)]
    changed_dates = sorted({snapshot["snapshot_date"] for snapshot in changed})
    intervals = [
        (date.fromisoformat(right) - date.fromisoformat(left)).days
        for left, right in zip(changed_dates, changed_dates[1:])
    ]
    daily: dict[str, dict] = {}
    cursor = start_day
    while cursor <= end_day:
        day = cursor.isoformat()
        daily[day] = {"date": day, "captures": 0, "changed": 0, "severity": 0.0}
        cursor += timedelta(days=1)
    pages: dict[str, dict] = {}
    for snapshot in snapshots:
        day = daily.setdefault(snapshot["snapshot_date"], {"date": snapshot["snapshot_date"], "captures": 0, "changed": 0, "severity": 0.0})
        day["captures"] += 1
        score = _effective_score(snapshot)
        if _has_meaningful_change(snapshot):
            day["changed"] += 1
            day["severity"] = max(day["severity"], score)
        page = pages.setdefault(snapshot.get("page_path") or "/", {"page": snapshot.get("page_path") or "/", "captures": 0, "changed": 0, "total_score": 0.0})
        page["captures"] += 1
        if _has_meaningful_change(snapshot):
            page["changed"] += 1
            page["total_score"] += score
    page_activity = []
    for page in pages.values():
        page_activity.append({
            "page": page["page"],
            "captures": page["captures"],
            "changed": page["changed"],
            "average_severity": round(page["total_score"] / max(page["changed"], 1), 4),
        })
    page_activity.sort(key=lambda item: (item["changed"], item["average_severity"]), reverse=True)
    return {
        "start_date": start,
        "end_date": end,
        "range_days": range_days,
        "total_snapshots": len(snapshots),
        "excluded_visuals": sum(bool(s.get("visual_exclusion")) and not s.get("text_exclusion") for s in snapshots),
        "incomplete_captures": sum(bool(s.get("text_exclusion")) for s in snapshots),
        "changed": len(changed),
        "changed_days": len(changed_dates),
        "change_day_rate": round(len(changed_dates) / max(range_days, 1), 4),
        "capture_change_rate": round(len(changed) / max(len(snapshots), 1), 4),
        "average_interval_days": round(mean(intervals), 1) if intervals else None,
        "average_severity": round(mean(_effective_score(snapshot) for snapshot in changed), 4) if changed else 0.0,
        "major_changes": sum(1 for snapshot in changed if _effective_score(snapshot) >= 0.25),
        "daily": list(daily.values()),
        "page_activity": page_activity[:10],
        "highlights": sorted(changed, key=_effective_score, reverse=True)[:10],
    }


def snapshot_period_stats(conn: sqlite3.Connection, brand_id: str | None, monitor_id: str | None,
                          start: str, end: str, *, snapshots: list[dict] | None = None) -> dict:
    if snapshots is None:
        snapshots = _query_snapshots(conn, start, end, brand_id, monitor_id)
    return _period_stats(snapshots, start, end)


def _summary_payload(conn: sqlite3.Connection, brand_id: str | None, monitor_id: str | None, start: str, end: str,
                     *, snapshots: list[dict] | None = None) -> dict:
    current = snapshot_period_stats(conn, brand_id, monitor_id, start, end, snapshots=snapshots)
    start_day, end_day = date.fromisoformat(start), date.fromisoformat(end)
    period_days = (end_day - start_day).days + 1
    previous_end = start_day - timedelta(days=1)
    previous_start = previous_end - timedelta(days=period_days - 1)
    previous = snapshot_period_stats(conn, brand_id, monitor_id, previous_start.isoformat(), previous_end.isoformat())
    if current["changed_days"] > previous["changed_days"]:
        trend = "more_active"
    elif current["changed_days"] < previous["changed_days"]:
        trend = "more_stable"
    else:
        trend = "flat"
    if previous["changed"]:
        frequency_delta_pct = round((current["changed"] - previous["changed"]) / previous["changed"] * 100, 1)
    else:
        frequency_delta_pct = None if not current["changed"] else 100.0
    return {
        **current,
        "previous_period": previous,
        "comparison": {
            "trend": trend,
            "changed_delta": current["changed"] - previous["changed"],
            "changed_days_delta": current["changed_days"] - previous["changed_days"],
            "frequency_delta_pct": frequency_delta_pct,
            "severity_delta": round(current["average_severity"] - previous["average_severity"], 4),
        },
        "ai_configured": ai.is_configured(conn),
    }


@router.get("/monitors")
def list_monitors(brand_id: str | None = None, conn: sqlite3.Connection = Depends(get_conn)):
    rows = conn.execute(
        "SELECT * FROM web_monitors WHERE (? IS NULL OR brand_id = ?) ORDER BY created_at DESC",
        (brand_id, brand_id),
    ).fetchall()
    return {"monitors": [monitor_to_dict(conn, row) for row in rows]}


@router.post("/monitors", status_code=201)
def create_monitor(payload: WebMonitorIn, conn: sqlite3.Connection = Depends(get_conn)):
    url = normalize_url(payload.url)
    now = utc_now()
    monitor_id = new_id()
    conn.execute(
        """
        INSERT INTO web_monitors (id, brand_id, product_id, name, url, scope, crawl_limit,
            cadence, check_interval_minutes, snapshot_interval_minutes, status, created_at, updated_at)
        VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 'active', ?, ?)
        """,
        (
            monitor_id, payload.brand_id, payload.product_id, payload.name or host_key(url), url,
            payload.scope, payload.crawl_limit, payload.cadence, payload.check_interval_minutes,
            payload.snapshot_interval_minutes, now, now,
        ),
    )
    monitor = dict(conn.execute("SELECT * FROM web_monitors WHERE id = ?", (monitor_id,)).fetchone())
    capture_queued = False
    try:
        snapshots = capture_monitor(conn, monitor) if payload.capture_now else []
    except SnapshotCaptureBusy:
        _queue_capture(monitor)
        snapshots = []
        capture_queued = True
    result = monitor_to_dict(conn, conn.execute("SELECT * FROM web_monitors WHERE id = ?", (monitor_id,)).fetchone())
    result["snapshots"] = snapshots
    if capture_queued:
        result["capture_queued"] = True
    return result


@router.put("/monitors/{monitor_id}")
def update_monitor(monitor_id: str, payload: WebMonitorUpdate, conn: sqlite3.Connection = Depends(get_conn)):
    existing = conn.execute("SELECT * FROM web_monitors WHERE id = ?", (monitor_id,)).fetchone()
    if not existing:
        raise HTTPException(status_code=404, detail="Monitor not found")
    existing_data = dict(existing)
    update_data = payload.model_dump(exclude_none=True)
    if "url" in update_data:
        try:
            update_data["url"] = normalize_url(update_data["url"])
        except ValueError as exc:
            raise HTTPException(status_code=422, detail=str(exc)) from exc
    data = {**existing_data, **update_data, "updated_at": utc_now()}
    data["name"] = clean_text(data.get("name")) or host_key(data["url"])
    conn.execute(
        """
        UPDATE web_monitors
        SET name = ?, url = ?, status = ?, scope = ?, crawl_limit = ?, cadence = ?,
            check_interval_minutes = ?, snapshot_interval_minutes = ?, updated_at = ?
        WHERE id = ?
        """,
        (
            data["name"], data["url"], data["status"], data["scope"], data["crawl_limit"], data["cadence"],
            data["check_interval_minutes"], data["snapshot_interval_minutes"], data["updated_at"], monitor_id,
        ),
    )
    if data["url"] != existing_data["url"]:
        conn.execute(
            """UPDATE web_monitors
               SET last_check_at = NULL, last_snapshot_at = NULL, last_change_score = 0,
                   last_change_summary = NULL, last_status = NULL, last_error = NULL,
                   snapshot_retry_count = 0, next_snapshot_retry_at = NULL,
                   last_snapshot_attempt_at = NULL
               WHERE id = ?""",
            (monitor_id,),
        )
    return monitor_to_dict(conn, conn.execute("SELECT * FROM web_monitors WHERE id = ?", (monitor_id,)).fetchone())


def _delete_snapshot_files(rows) -> None:
    root = SNAPSHOT_DIR.resolve()
    for row in rows:
        for filename in (row["screenshot_path"], row["html_path"]):
            if not filename:
                continue
            path = (SNAPSHOT_DIR / filename).resolve()
            if path.parent != root:
                continue
            if filename == row["screenshot_path"]:
                delete_screenshot(path)
            elif path.is_file():
                path.unlink(missing_ok=True)


@router.delete("/monitors/{monitor_id}")
def delete_monitor(monitor_id: str, conn: sqlite3.Connection = Depends(get_conn)):
    files = conn.execute(
        "SELECT screenshot_path, html_path FROM web_snapshots WHERE monitor_id = ?",
        (monitor_id,),
    ).fetchall()
    _delete_snapshot_files(files)
    conn.execute("DELETE FROM web_snapshot_analyses WHERE monitor_id = ?", (monitor_id,))
    conn.execute("DELETE FROM web_snapshots WHERE monitor_id = ?", (monitor_id,))
    conn.execute("DELETE FROM web_monitors WHERE id = ?", (monitor_id,))
    return {"deleted": monitor_id}


@router.post("/monitors/{monitor_id}/capture")
def capture(monitor_id: str, conn: sqlite3.Connection = Depends(get_conn)):
    row = conn.execute("SELECT * FROM web_monitors WHERE id = ?", (monitor_id,)).fetchone()
    if not row:
        raise HTTPException(status_code=404, detail="Monitor not found")
    _queue_capture(dict(row))
    return {
        "queued": True,
        "monitor_id": monitor_id,
        "message": "截图任务已排队，完成后会出现在时间线中",
    }


@router.get("/snapshots/{snapshot_id}/preview")
def snapshot_preview(snapshot_id: str, request: Request, width: int = PREVIEW_WIDTHS[0], conn: sqlite3.Connection = Depends(get_conn)):
    if width not in PREVIEW_WIDTHS:
        raise HTTPException(status_code=422, detail="不支持的预览图尺寸")
    row = conn.execute("SELECT screenshot_path FROM web_snapshots WHERE id = ?", (snapshot_id,)).fetchone()
    if not row or not row["screenshot_path"]:
        raise HTTPException(status_code=404, detail="快照没有截图")
    source = (SNAPSHOT_DIR / row["screenshot_path"]).resolve()
    if source.parent != SNAPSHOT_DIR.resolve() or not source.is_file():
        raise HTTPException(status_code=404, detail="找不到截图文件")
    try:
        path = ensure_preview(source, width)
        response = FileResponse(path, media_type="image/webp", stat_result=path.stat())
    except (OSError, ValueError, Image.DecompressionBombError) as exc:
        raise HTTPException(status_code=404, detail="无法生成预览图") from exc
    response.headers["Cache-Control"] = "private, max-age=31536000, immutable"
    # Access-controlled installations revalidate cached files on each visit.
    if StaticFiles().is_not_modified(response.headers, request.headers):
        return NotModifiedResponse(response.headers)
    return response


@router.get("/snapshots/{snapshot_id}/comparison")
def snapshot_comparison(snapshot_id: str, region: int = 0, conn: sqlite3.Connection = Depends(get_conn), full: bool = False):
    """Render a focused before/after image for one stored visual-change region."""
    row = conn.execute("SELECT * FROM web_snapshots WHERE id = ?", (snapshot_id,)).fetchone()
    if not row:
        raise HTTPException(status_code=404, detail="快照不存在")
    current = dict(row)
    if _failed_capture_metadata(current.get("raw_json")):
        raise HTTPException(status_code=422, detail="截图失败记录不能用于网页变化对比")
    if not current.get("screenshot_path"):
        raise HTTPException(status_code=404, detail="当前快照没有截图")
    previous = conn.execute(
        f"""
        SELECT * FROM web_snapshots
        WHERE monitor_id = ? AND page_key = ? AND created_at < ? AND screenshot_path IS NOT NULL
          AND ({_VALID_CAPTURE_SQL})
        ORDER BY created_at DESC, id DESC LIMIT 1
        """,
        (current.get("monitor_id"), current.get("page_key"), current.get("created_at")),
    ).fetchone()
    if not previous:
        raise HTTPException(status_code=404, detail="没有可用于对比的上一张截图")

    regions = [] if full else json.loads(current.get("visual_regions_json") or "[]")
    selected_regions = None
    if regions:
        if region < 0 or region >= len(regions):
            raise HTTPException(status_code=404, detail="变化区域不存在")
        selected_regions = [regions[region]]
    elif region != 0:
        raise HTTPException(status_code=404, detail="变化区域不存在")

    comparison = visual_comparison_image(
        previous["screenshot_path"],
        current["screenshot_path"],
        selected_regions,
    )
    if not comparison:
        raise HTTPException(status_code=404, detail="无法生成截图对比")
    return Response(
        content=base64.b64decode(comparison["data"]),
        media_type=comparison["media_type"],
        headers={"Cache-Control": "public, max-age=31536000, immutable"},
    )


@router.delete("/snapshots/{snapshot_id}")
def delete_snapshot(snapshot_id: str, conn: sqlite3.Connection = Depends(get_conn)):
    row = conn.execute("SELECT * FROM web_snapshots WHERE id = ?", (snapshot_id,)).fetchone()
    if not row:
        raise HTTPException(status_code=404, detail="Snapshot not found")
    item = dict(row)
    _delete_snapshot_files([item])
    conn.execute(
        "DELETE FROM web_snapshot_analyses WHERE monitor_id = ? OR brand_id = ?",
        (item.get("monitor_id"), item.get("brand_id")),
    )
    conn.execute("DELETE FROM web_snapshots WHERE id = ?", (snapshot_id,))
    return {"deleted": snapshot_id, "monitor_id": item.get("monitor_id")}


@router.get("/snapshots")
def list_snapshots(
    brand_id: str | None = None,
    monitor_id: str | None = None,
    days: int = 30,
    start_date: str | None = None,
    end_date: str | None = None,
    conn: sqlite3.Connection = Depends(get_conn),
):
    start, end = _resolve_window(days, start_date, end_date)
    return {"snapshots": _query_snapshots(conn, start, end, brand_id, monitor_id, limit=500), "range": {"start": start, "end": end}}


@router.get("/summary")
def web_summary(
    brand_id: str | None = None,
    monitor_id: str | None = None,
    days: int = 30,
    start_date: str | None = None,
    end_date: str | None = None,
    conn: sqlite3.Connection = Depends(get_conn),
):
    start, end = _resolve_window(days, start_date, end_date)
    return _summary_payload(conn, brand_id, monitor_id, start, end)


@router.post("/analyze")
def analyze_snapshots(
    brand_id: str | None = None,
    monitor_id: str | None = None,
    days: int = 30,
    start_date: str | None = None,
    end_date: str | None = None,
    refresh: bool = False,
    cached_only: bool = False,
    conn: sqlite3.Connection = Depends(get_conn),
    background: bool = False,
    prepared: bool = False,
):
    start, end = _resolve_window(days, start_date, end_date)
    snapshot_ids = [row["id"] for row in _query_snapshots(
        conn, start, end, brand_id, monitor_id, descending=False, ids_only=True,
    )]
    miss = {"cache_miss": True, "cached": False, "range": {"start": start, "end": end}}
    if not snapshot_ids:
        if cached_only:
            return miss
        raise HTTPException(status_code=400, detail="所选时间范围内没有网页快照")
    previous = None
    if background or not refresh:
        cached = conn.execute(
            """
            SELECT * FROM web_snapshot_analyses
            WHERE brand_id IS ? AND monitor_id IS ? AND start_date = ? AND end_date = ?
              AND json_extract(result_json, '$.analysis_version') = ?
            ORDER BY created_at DESC, rowid DESC LIMIT 1
            """,
            (brand_id, monitor_id, start, end, WEB_ANALYSIS_VERSION),
        ).fetchone()
        # A daily report remains readable after more snapshots arrive that day.
        # Explicit refresh still analyzes the current set of snapshots.
        daily_read = prepared and cached_only and (date.fromisoformat(end) - date.fromisoformat(start)).days == 6
        if cached and _is_recent(cached["created_at"]) and (daily_read or json.loads(cached["snapshot_ids_json"] or "[]") == snapshot_ids):
            previous = json.loads(cached["result_json"] or "{}")
            previous.update({"cached": True, "created_at": cached["created_at"], "analysis_id": cached["id"],
                             "range": {"start": start, "end": end}})

    if background:
        key = "web-analysis:" + json.dumps([brand_id, monitor_id, start, end])
        job = analysis_job(
            conn, key, lambda worker: _generate_snapshot_analysis(worker, brand_id, monitor_id, start, end),
            start=not cached_only and (refresh or previous is None), refresh=True,
            revision=json.dumps([WEB_ANALYSIS_VERSION, snapshot_ids]),
        )
        if job.get("generation", {}).get("status") == "completed":
            return {**job, "cached": True}
        return {**(previous or miss), **job}
    if previous and not refresh:
        return previous
    if cached_only:
        return miss
    return _generate_snapshot_analysis(conn, brand_id, monitor_id, start, end)


def _generate_snapshot_analysis(conn: sqlite3.Connection, brand_id: str | None, monitor_id: str | None,
                                start: str, end: str) -> dict:
    snapshots = _query_snapshots(conn, start, end, brand_id, monitor_id, descending=False)
    if not snapshots:
        raise HTTPException(status_code=400, detail="所选时间范围内没有网页快照")
    snapshot_ids = [snapshot["id"] for snapshot in snapshots]
    # Below the cap the two orders contain identical captures. At the cap,
    # keep the independent descending query for the summary's newest window.
    current = list(reversed(snapshots)) if len(snapshots) < _SNAPSHOT_QUERY_LIMIT else None
    summary = _summary_payload(conn, brand_id, monitor_id, start, end, snapshots=current)
    candidates = sorted(
        [snapshot for snapshot in snapshots if _has_meaningful_change(snapshot)],
        key=_effective_score,
        reverse=True,
    )[:6]
    events = []
    for snapshot in candidates:
        previous = conn.execute(
            "SELECT screenshot_path FROM web_snapshots WHERE id = ?", (snapshot["previous_snapshot_id"],)
        ).fetchone()
        if not previous or not previous["screenshot_path"] or not snapshot.get("screenshot_path"):
            continue
        events.append({
            "date": snapshot["snapshot_date"],
            "page": snapshot.get("page_path") or "/",
            "visual_score": snapshot.get("visual_change_score"),
            "text_score": snapshot.get("change_score") or 0,
            "text_changes": snapshot.get("changes") or [],
            "visual_exclusion": snapshot.get("visual_exclusion"),
            "image": None if snapshot.get("visual_exclusion") else visual_comparison_image(
                previous["screenshot_path"], snapshot["screenshot_path"], snapshot.get("visual_regions") or []),
        })

    monitor_name = "全部网页监控"
    if monitor_id:
        monitor = conn.execute("SELECT name FROM web_monitors WHERE id = ?", (monitor_id,)).fetchone()
        monitor_name = monitor["name"] if monitor else monitor_name
    if not events:
        result = {
            "summary": "所选时间范围内没有检测到足够明确的视觉或文本变化。",
            "highlights": [],
            "change_categories": [],
            "major_events": [],
            "frequency_assessment": f"本期共采集 {summary['total_snapshots']} 次，未确认有效变化。",
            "business_signals": [],
            "caveats": [] if any(s.get("previous_snapshot_id") for s in snapshots) else [
                "至少需要两张可正常读取的同页面截图才能进行视觉对比。"],
            "model": "deterministic",
        }
    else:
        if not ai.is_configured(conn):
            raise HTTPException(status_code=400, detail="尚未配置支持图片输入的大模型 Token，请先在设置中填写。")
        try:
            compact_stats = {
                "range_days": summary["range_days"],
                "total_snapshots": summary["total_snapshots"],
                "excluded_visuals": summary["excluded_visuals"],
                "changed": summary["changed"],
                "changed_days": summary["changed_days"],
                "change_day_rate": summary["change_day_rate"],
                "average_interval_days": summary["average_interval_days"],
                "average_severity": summary["average_severity"],
                "major_changes": summary["major_changes"],
                "comparison": summary["comparison"],
                "previous_period": {
                    "start_date": summary["previous_period"]["start_date"],
                    "end_date": summary["previous_period"]["end_date"],
                    "total_snapshots": summary["previous_period"]["total_snapshots"],
                    "changed": summary["previous_period"]["changed"],
                    "changed_days": summary["previous_period"]["changed_days"],
                    "average_interval_days": summary["previous_period"]["average_interval_days"],
                    "average_severity": summary["previous_period"]["average_severity"],
                },
            }
            result = ai.analyze_web_snapshots(
                conn,
                events,
                {"start": start, "end": end, "monitor": monitor_name, "stats": compact_stats},
            )
        except ai.LlmError as exc:
            raise HTTPException(status_code=502, detail=str(exc)) from exc

    if summary["excluded_visuals"]:
        result.setdefault("caveats", []).append(
            f"有 {summary['excluded_visuals']} 次对比因浮层遮挡或页面渲染差异，仅采用文字证据。")
    if summary["incomplete_captures"]:
        result.setdefault("caveats", []).append(
            f"有 {summary['incomplete_captures']} 次对比正文不完整，未计入有效变化。")
    result["analysis_version"] = WEB_ANALYSIS_VERSION
    analysis_id = new_id()
    created_at = utc_now()
    conn.execute(
        """
        INSERT INTO web_snapshot_analyses
            (id, brand_id, monitor_id, start_date, end_date, snapshot_ids_json, result_json, model, created_at)
        VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
        """,
        (
            analysis_id, brand_id, monitor_id, start, end,
            json.dumps(snapshot_ids, ensure_ascii=False), json.dumps(result, ensure_ascii=False), result.get("model"), created_at,
        ),
    )
    result.update({"cached": False, "created_at": created_at, "analysis_id": analysis_id, "range": {"start": start, "end": end}})
    return result


def _is_recent(value: str | None) -> bool:
    if not value:
        return False
    try:
        created = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
        return datetime.now(timezone.utc) - created < timedelta(hours=24)
    except (TypeError, ValueError):
        return False
