"""Refresh derived web comparisons and each historical analysis scope once."""
from collections import Counter
from concurrent.futures import ThreadPoolExecutor
import json
import os
from pathlib import Path
import time

from server.db import db
from server.domains import web


def rescore(conn):
    counts = Counter()
    rows = conn.execute(f"""
        SELECT id FROM web_snapshots WHERE ({web._VALID_CAPTURE_SQL})
        ORDER BY monitor_id, page_key, created_at, id
    """).fetchall()
    previous = None
    for (snapshot_id,) in rows:
        row = conn.execute("SELECT * FROM web_snapshots WHERE id=?", (snapshot_id,)).fetchone()
        if not row:
            continue
        row = dict(row)
        meta = json.loads(row.get("raw_json") or "{}")
        if previous and (previous["monitor_id"], previous["page_key"]) != (row["monitor_id"], row["page_key"]):
            previous = None
        if meta.get("comparison_version") == web.WEB_ANALYSIS_VERSION or (
            meta.get("comparison_version") == 2 and web.WEB_ANALYSIS_VERSION == 3 and not meta.get("visual_exclusion")
        ):
            counts["already_current"] += 1
            previous = row
            continue
        name = row["screenshot_path"]
        if name and Path(name).name != name:
            raise ValueError("Unexpected snapshot path")
        if name and not meta.get("consent_guard"):
            try:
                web.ensure_preview(web.SNAPSHOT_DIR / name, web.PREVIEW_WIDTHS[0])
            except (OSError, ValueError, web.Image.DecompressionBombError):
                counts["unavailable_previews"] += 1
        current = dict(title=row["title"], text=row["text_excerpt"] or "", text_hash=row["text_hash"])
        stored = dict(available=True, score=row["visual_change_score"] or 0,
                      ratio=row["visual_change_ratio"] or 0, regions=json.loads(row["visual_regions_json"] or "[]"))
        meta.pop("visual_exclusion", None)
        meta.pop("text_exclusion", None)
        meta.pop("offer_replaced", None)
        text, summary, changes, visual = web.compare_capture(current, previous, meta, name, stored_visual=stored)
        if visual is stored:
            counts["retained_visual"] += 1
        if meta.get("text_exclusion"):
            counts["incomplete"] += 1
        elif meta.get("visual_exclusion"):
            counts["text_only"] += 1
        meta["comparison_version"] = web.WEB_ANALYSIS_VERSION
        # Leave source text, timestamps, screenshots and archives untouched.
        meta.setdefault("original_comparison", {
            k: row[k] for k in ("change_score", "visual_change_score", "visual_change_ratio",
                               "visual_regions_json", "summary", "changes_json")
        })
        conn.execute("""
            UPDATE web_snapshots SET change_score=?,visual_change_score=?,visual_change_ratio=?,
            visual_regions_json=?,summary=?,changes_json=?,raw_json=? WHERE id=?
        """, (text, visual.get("score"), visual.get("ratio"), json.dumps(visual.get("regions") or []),
              summary, json.dumps(changes, ensure_ascii=False), json.dumps(meta, ensure_ascii=False), snapshot_id))
        counts["rescored"] += 1
        if counts["rescored"] % 50 == 0:
            print("snapshot-maintenance", dict(counts), flush=True)
        previous = row
    return counts


def refresh(scope):
    brand, monitor, start, end = scope
    with db() as conn:
        ids = [s["id"] for s in web._query_snapshots(conn, start, end, brand, monitor, descending=False, ids_only=True)]
        if not ids:
            return "empty"
        latest = conn.execute("""
            SELECT result_json,snapshot_ids_json FROM web_snapshot_analyses
            WHERE brand_id IS ? AND monitor_id IS ? AND start_date=? AND end_date=?
            ORDER BY created_at DESC, rowid DESC LIMIT 1
        """, scope).fetchone()
        if (latest and json.loads(latest["result_json"] or "{}").get("analysis_version") == web.WEB_ANALYSIS_VERSION
                and json.loads(latest["snapshot_ids_json"] or "[]") == ids):
            return "current"
        for attempt in range(2):
            try:
                result = web.analyze_snapshots(brand, monitor, start_date=start, end_date=end, refresh=True, conn=conn)
                if result["analysis_version"] != web.WEB_ANALYSIS_VERSION or not result.get("summary"):
                    raise ValueError("Missing report")
                return "deterministic" if result.get("model") == "deterministic" else "model"
            except Exception as exc:
                if attempt:
                    print("snapshot-maintenance report error", start, end, type(exc).__name__, flush=True)
                    return "failed"
                time.sleep(8)


def main():
    if hasattr(os, "nice"):
        os.nice(10)
    with db() as conn:
        print("snapshot-maintenance captures complete", dict(rescore(conn)), flush=True)
        scopes = [tuple(row) for row in conn.execute("""
            SELECT DISTINCT brand_id, monitor_id, start_date, end_date
            FROM web_snapshot_analyses ORDER BY end_date DESC, start_date DESC, brand_id
        """)]
    reports = Counter()
    print("snapshot-maintenance report windows", len(scopes), flush=True)
    with ThreadPoolExecutor(max_workers=2) as pool:
        for status in pool.map(refresh, scopes):
            reports[status] += 1
            print("snapshot-maintenance reports", dict(reports), flush=True)
    if reports["failed"]:
        raise SystemExit(1)


if __name__ == "__main__":
    main()
