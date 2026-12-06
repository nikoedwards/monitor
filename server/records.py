"""Unified record read/write helpers shared by collectors and domains."""
from __future__ import annotations

import json
import hashlib
import re
import sqlite3
from urllib.parse import parse_qs, urlparse

from .nlp import analyze_text
from .util import clean_text, new_id, utc_now


def _youtube_thumbnail_from_url(url: str) -> str:
    value = clean_text(url)
    if not value:
        return ""
    try:
        parsed = urlparse(value)
    except ValueError:
        return ""
    host = (parsed.hostname or "").lower()
    video_id = ""
    if host == "youtu.be":
        video_id = parsed.path.strip("/").split("/", 1)[0]
    elif host == "youtube.com" or host.endswith(".youtube.com"):
        video_id = (parse_qs(parsed.query).get("v") or [""])[0]
        if not video_id:
            match = re.match(r"^/(?:shorts|embed|live)/([^/?#]+)", parsed.path)
            video_id = match.group(1) if match else ""
    if not re.fullmatch(r"[A-Za-z0-9_-]{6,32}", video_id or ""):
        return ""
    return f"https://i.ytimg.com/vi/{video_id}/hqdefault.jpg"


def _google_name_matches_brand(name: str, brand: dict) -> bool:
    """Recognize a stored advertiser name that still plausibly belongs to a brand."""
    normalized_name = re.sub(r"[_\W]+", " ", clean_text(name).casefold()).strip()
    if not normalized_name:
        return False
    candidates: list[str] = []
    if isinstance(brand, dict):
        brand_name = clean_text(brand.get("name"))
        if brand_name:
            candidates.append(brand_name)
        try:
            keywords = json.loads(brand.get("monitoring_keywords_json") or "[]")
        except (TypeError, ValueError):
            keywords = []
        candidates.extend(value for value in keywords if isinstance(value, str) and value.strip())
    for candidate in candidates:
        normalized = re.sub(r"[_\W]+", " ", candidate.casefold()).strip()
        if not normalized:
            continue
        if normalized_name == normalized or normalized_name.startswith(f"{normalized} "):
            return True
        first_token = normalized.split(" ", 1)[0]
        if len(first_token) >= 4 and normalized_name.startswith(f"{first_token} "):
            return True
    return False


def cleanup_google_ad_mismatches(
    conn: sqlite3.Connection,
    brand: dict,
    valid_advertiser_ids,
) -> int:
    """Delete stale Google ad rows after a complete, successful crawl.

    ``valid_advertiser_ids`` must come from the current crawl's verified
    SearchSuggestions/SearchCreatives result.  The helper deliberately uses
    the explicit ``raw_json.advertiser_id`` field as its only identity signal:
    rows with malformed JSON or a missing advertiser ID stay in place for
    manual review.  Callers must skip this helper whenever the crawl was
    partial, failed, truncated, or returned no valid creatives.
    """
    if not valid_advertiser_ids:
        return 0
    brand_id = brand.get("id") if isinstance(brand, dict) else clean_text(str(brand))
    if not brand_id:
        return 0
    if isinstance(valid_advertiser_ids, (str, int, float)) and not isinstance(valid_advertiser_ids, bool):
        valid_advertiser_ids = (valid_advertiser_ids,)
    valid_ids = {
        clean_text(str(value))
        for value in valid_advertiser_ids
        if isinstance(value, (str, int, float))
        and not isinstance(value, bool)
        and clean_text(str(value))
    }
    if not valid_ids:
        return 0
    rows = conn.execute(
        "SELECT id, page_name, raw_json, ad_external_id FROM ad_entities "
        "WHERE brand_id = ? AND source_id = 'google_ads'",
        (brand_id,),
    ).fetchall()
    stale: list[tuple[str, str]] = []
    for row in rows:
        try:
            raw = json.loads(row["raw_json"] or "")
        except (TypeError, ValueError, json.JSONDecodeError):
            continue
        if not isinstance(raw, dict):
            continue
        raw_advertiser_id = raw.get("advertiser_id")
        advertiser_id = (
            clean_text(str(raw_advertiser_id))
            if isinstance(raw_advertiser_id, (str, int, float))
            and not isinstance(raw_advertiser_id, bool)
            else ""
        )
        if advertiser_id and advertiser_id not in valid_ids:
            page_name = clean_text(row["page_name"])
            if not page_name:
                page_name = clean_text(raw.get("page_name"))
            # A known brand-like advertiser name is retained even when its
            # account was absent from a partial suggestions response. This
            # prevents a transient query failure from deleting a legitimate
            # historical account while still removing obvious cross-brand rows.
            if page_name and _google_name_matches_brand(page_name, brand):
                continue
            stale.append((row["id"], clean_text(row["ad_external_id"])))
    for entity_id, external_id in stale:
        conn.execute("DELETE FROM ad_events WHERE entity_id = ?", (entity_id,))
        conn.execute("DELETE FROM ad_snapshots WHERE entity_id = ?", (entity_id,))
        conn.execute("DELETE FROM ad_entities WHERE id = ?", (entity_id,))
        if external_id:
            conn.execute(
                "DELETE FROM records WHERE source_id = 'google_ads' AND external_id = ?",
                (external_id,),
            )
    return len(stale)


def cleanup_meta_ad_mismatches(conn: sqlite3.Connection, brand: dict) -> int:
    """Remove obvious cross-advertiser rows created by Meta keyword search."""
    if conn is None:
        return 0
    brand_id = brand.get("id") if isinstance(brand, dict) else ""
    if not brand_id:
        return 0
    try:
        keywords = json.loads(brand.get("monitoring_keywords_json") or "[]")
    except (TypeError, ValueError, json.JSONDecodeError):
        keywords = []
    candidates = [clean_text(brand.get("name"))] + [clean_text(v) for v in keywords if isinstance(v, str)]
    candidates = [v.casefold() for v in candidates if v]
    rows = conn.execute(
        "SELECT id, page_name, ad_external_id FROM ad_entities WHERE brand_id = ? AND source_id = 'meta_ads'",
        (brand_id,),
    ).fetchall()
    stale = []
    for row in rows:
        name = clean_text(row["page_name"]).casefold()
        if not name or any(name == c or (name.startswith(c) and (len(name) == len(c) or not name[len(c)].isalnum())) for c in candidates):
            continue
        stale.append((row["id"], row["ad_external_id"]))
    for entity_id, external_id in stale:
        conn.execute("DELETE FROM ad_events WHERE entity_id = ?", (entity_id,))
        conn.execute("DELETE FROM ad_snapshots WHERE entity_id = ?", (entity_id,))
        conn.execute("DELETE FROM ad_entities WHERE id = ?", (entity_id,))
        conn.execute("DELETE FROM records WHERE source_id = 'meta_ads' AND external_id = ?", (external_id,))
    return len(stale)

def _cleanup_google_stale_ads(
    conn: sqlite3.Connection,
    brand_id: str,
    valid_advertiser_ids,
) -> int:
    """Compatibility wrapper using the lower-level brand-id signature."""
    return cleanup_google_ad_mismatches(conn, brand_id, valid_advertiser_ids)


def _merge_nonempty_mapping(previous: object, incoming: object) -> dict:
    """Keep previously observed ad metadata when a public crawl omits fields.

    Google preview scripts are intentionally sampled to keep a daily crawl
    bounded. A later sample can therefore contain an empty thumbnail/link
    even though an earlier observation had one. Do not erase that evidence
    from the materialized ad entity; incoming non-empty values still win.
    """
    merged = dict(previous) if isinstance(previous, dict) else {}
    if not isinstance(incoming, dict):
        return merged
    for key, value in incoming.items():
        if value in (None, "", [], {}):
            continue
        if key == "preview_fields" and isinstance(value, dict) and isinstance(merged.get(key), dict):
            merged[key] = _merge_nonempty_mapping(merged[key], value)
        else:
            merged[key] = value
    return merged


def upsert_ad_observation(conn: sqlite3.Connection, payload: dict) -> dict | None:
    """Persist the ad lifecycle separately from de-duplicated content records."""
    if payload.get("data_type") != "ad":
        return None
    brand_id = payload.get("brand_id")
    source_id = payload.get("source_id") or "meta_ads"
    external_id = payload.get("external_id")
    if not brand_id or not external_id:
        return None
    metrics = payload.get("metrics") or {}
    raw = payload.get("raw") or {}
    body = clean_text(payload.get("body"))
    creative_hash = hashlib.sha256(body.encode("utf-8")).hexdigest() if body else ""
    observed_at = payload.get("observed_at") or utc_now()
    observed_date = str(observed_at)[:10]
    started_at = payload.get("started_at") or payload.get("occurred_at")
    stopped_at = payload.get("stopped_at") or raw.get("ad_delivery_stop_time")
    status = payload.get("active_status") or metrics.get("active_status") or ("inactive" if stopped_at else "active")
    platforms = metrics.get("publisher_platforms") or []
    link_urls = metrics.get("ad_creative_link_urls") or []
    row = conn.execute(
        "SELECT * FROM ad_entities WHERE brand_id = ? AND source_id = ? AND ad_external_id = ?",
        (brand_id, source_id, external_id),
    ).fetchone()
    now = utc_now()
    events: list[tuple[str, dict]] = []
    if row is None:
        entity_id = new_id()
        conn.execute(
            """INSERT INTO ad_entities
            (id, brand_id, source_id, ad_external_id, platform, page_id, page_name,
             snapshot_url, creative_body, creative_hash, started_at, stopped_at,
             active_status, publisher_platforms_json, link_urls_json, raw_json,
             first_seen_at, last_seen_at, created_at, updated_at)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
            (entity_id, brand_id, source_id, external_id, payload.get("platform") or "meta",
             raw.get("page_id") or metrics.get("page_id"), payload.get("author") or raw.get("page_name"), payload.get("url"),
             body, creative_hash, started_at, stopped_at, status,
             json.dumps(platforms, ensure_ascii=False), json.dumps(link_urls, ensure_ascii=False),
             json.dumps(raw, ensure_ascii=False), observed_at, observed_at, now, now),
        )
        events.append(("discovered", {"active_status": status}))
        entity = conn.execute("SELECT * FROM ad_entities WHERE id = ?", (entity_id,)).fetchone()
    else:
        entity_id = row["id"]
        # Public ad previews can be temporarily incomplete (for example when
        # Google's preview script is rate-limited). Keep previously observed
        # links and media instead of replacing them with empty values during a
        # later lifecycle refresh.
        previous_body = clean_text(row["creative_body"])
        preview_fields = raw.get("preview_fields") if isinstance(raw, dict) else None
        preview_has_copy = isinstance(preview_fields, dict) and any(
            clean_text(preview_fields.get(key))
            for key in ("headline", "long_headline", "description")
        )
        fallback_author = clean_text(payload.get("author") or raw.get("page_name")) if isinstance(raw, dict) else ""
        if previous_body and (
            not body
            or (source_id == "google_ads" and not preview_has_copy and body == fallback_author)
        ):
            body = previous_body
            creative_hash = row["creative_hash"] or hashlib.sha256(body.encode("utf-8")).hexdigest()
        try:
            previous_raw = json.loads(row["raw_json"] or "{}")
        except (TypeError, ValueError):
            previous_raw = {}
        merged_raw = _merge_nonempty_mapping(previous_raw, raw)
        try:
            previous_links = json.loads(row["link_urls_json"] or "[]")
        except (TypeError, ValueError):
            previous_links = []
        stored_links = link_urls if link_urls else previous_links
        try:
            previous_platforms = json.loads(row["publisher_platforms_json"] or "[]")
        except (TypeError, ValueError):
            previous_platforms = []
        stored_platforms = platforms if platforms else previous_platforms
        if row["creative_hash"] and creative_hash and row["creative_hash"] != creative_hash:
            events.append(("creative_changed", {"previous_hash": row["creative_hash"], "creative_hash": creative_hash}))
        if row["active_status"] != status:
            events.append(("status_changed", {"from": row["active_status"], "to": status}))
        if row["started_at"] != started_at and started_at:
            events.append(("start_time_changed", {"from": row["started_at"], "to": started_at}))
        conn.execute(
            """UPDATE ad_entities SET page_id = ?, page_name = ?, snapshot_url = ?,
               creative_body = ?, creative_hash = ?, started_at = COALESCE(?, started_at),
               stopped_at = ?, active_status = ?, publisher_platforms_json = ?,
               link_urls_json = ?, raw_json = ?, last_seen_at = ?, updated_at = ? WHERE id = ?""",
            (raw.get("page_id") or metrics.get("page_id") or merged_raw.get("page_id"), payload.get("author") or raw.get("page_name") or merged_raw.get("page_name"), payload.get("url") or row["snapshot_url"],
             body, creative_hash, started_at, stopped_at, status,
             json.dumps(stored_platforms, ensure_ascii=False), json.dumps(stored_links, ensure_ascii=False),
             json.dumps(merged_raw, ensure_ascii=False), observed_at, now, entity_id),
        )
    conn.execute("DELETE FROM hidden_marketing_ads WHERE entity_id=?", (entity_id,))
    conn.execute(
        """INSERT OR IGNORE INTO ad_snapshots
        (id, entity_id, brand_id, observed_at, observed_date, active_status, started_at,
         stopped_at, creative_body, creative_hash, publisher_platforms_json, metrics_json,
         raw_json, created_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
        (new_id(), entity_id, brand_id, observed_at, observed_date, status, started_at,
         stopped_at, body, creative_hash, json.dumps(platforms, ensure_ascii=False),
         json.dumps(metrics, ensure_ascii=False), json.dumps(raw, ensure_ascii=False), now),
    )
    for event_type, details in events:
        conn.execute(
            "INSERT INTO ad_events (id, entity_id, brand_id, event_type, event_at, details_json, created_at) VALUES (?, ?, ?, ?, ?, ?, ?)",
            (new_id(), entity_id, brand_id, event_type, observed_at, json.dumps(details, ensure_ascii=False), now),
        )
    return {"entity_id": entity_id, "events": [kind for kind, _ in events]}

RECORD_TEXT_KEYS = ("body", "text", "content", "comment", "review", "description")


def _resolve_body(payload: dict) -> str:
    for key in RECORD_TEXT_KEYS:
        value = clean_text(payload.get(key))
        if value:
            return value
    return clean_text(payload.get("title"))


def build_record(payload: dict) -> dict:
    body = _resolve_body(payload)
    if not body:
        raise ValueError("Record requires text content")
    analysis = analyze_text(f"{payload.get('title', '')} {body}")
    return {
        "id": payload.get("id") or new_id(),
        "source_id": payload.get("source_id") or "manual_csv",
        "brand_id": payload.get("brand_id"),
        "product_id": payload.get("product_id"),
        "link_id": payload.get("link_id"),
        "external_id": payload.get("external_id"),
        "data_type": payload.get("data_type") or "user_voice",
        "dimension": payload.get("dimension"),
        "channel": payload.get("channel"),
        "platform": clean_text(payload.get("platform")),
        "title": clean_text(payload.get("title")),
        "author": clean_text(payload.get("author")),
        "body": body,
        "url": clean_text(payload.get("url")),
        "region": clean_text(payload.get("region")),
        "language": clean_text(payload.get("language")),
        # A social collector may legitimately lack a publication timestamp
        # when a platform omits it. Keep that field unknown rather than
        # turning the crawl time into a false event time.
        "occurred_at": (
            payload.get("occurred_at")
            if payload.get("occurred_at")
            or (payload.get("channel") == "social" and payload.get("data_type") == "social_post")
            else utc_now()
        ),
        "sentiment": payload.get("sentiment") or analysis["sentiment"],
        "sentiment_score": payload.get("sentiment_score")
        if payload.get("sentiment_score") is not None
        else analysis["sentiment_score"],
        "intent": payload.get("intent") or analysis["intent"],
        "topics_json": json.dumps(payload.get("topics") or analysis["topics"], ensure_ascii=False),
        "metrics_json": json.dumps(payload.get("metrics") or {}, ensure_ascii=False),
        "raw_json": json.dumps(payload.get("raw") or {}, ensure_ascii=False),
        "created_at": utc_now(),
    }


_COLUMNS = (
    "id", "source_id", "brand_id", "product_id", "link_id", "external_id",
    "data_type", "dimension", "channel", "platform", "title", "author", "body",
    "url", "region", "language", "occurred_at", "sentiment", "sentiment_score",
    "intent", "topics_json", "metrics_json", "raw_json", "created_at",
)


def insert_record(conn: sqlite3.Connection, payload: dict) -> dict:
    record = build_record(payload)
    placeholders = ", ".join("?" for _ in _COLUMNS)
    conn.execute(
        f"INSERT INTO records ({', '.join(_COLUMNS)}) VALUES ({placeholders})",
        tuple(record[col] for col in _COLUMNS),
    )
    return record


def insert_record_if_new(conn: sqlite3.Connection, payload: dict) -> dict | None:
    external_id = payload.get("external_id")
    source_id = payload.get("source_id")
    if external_id:
        try:
            existing = conn.execute(
                "SELECT id, title, body, author, occurred_at, metrics_json FROM records WHERE source_id = ? AND external_id = ?",
                (source_id, external_id),
            ).fetchone()
        except sqlite3.OperationalError:
            # Keep thumbnail dedupe working for minimal maintenance tables;
            # body enrichment applies only to the full records schema.
            existing = conn.execute(
                "SELECT id, metrics_json FROM records WHERE source_id = ? AND external_id = ?",
                (source_id, external_id),
            ).fetchone()
        if existing:
            if source_id == "amazon_reviews" and (payload.get("raw") or {}).get("text_scope") == "full":
                excerpt = conn.execute("SELECT 1 FROM records WHERE id=? AND json_extract(raw_json,'$.text_scope')='excerpt'",
                                       (existing["id"],)).fetchone()
                if excerpt:
                    enriched = build_record({**payload, "occurred_at": payload.get("occurred_at") or existing["occurred_at"]})
                    fields = ("title", "body", "url", "author", "occurred_at", "sentiment", "sentiment_score",
                              "topics_json", "intent", "metrics_json", "raw_json")
                    conn.execute("UPDATE records SET " + ", ".join(f"{field}=?" for field in fields) + " WHERE id=?",
                                 [enriched[field] for field in fields] + [existing["id"]])
                    return None
            if source_id == "reddit_search" and payload.get("_comu_reddit"):
                _refresh_comu_reddit_post(conn, existing, payload)
                return None
            app_metrics = payload.get("metrics") or {}
            if (payload.get("data_type") == "app_metric" and source_id in ("app_store_reviews", "google_play_reviews")
                    and payload.get("occurred_at") and (app_metrics.get("rating_count_observed") is True
                    or (source_id == "google_play_reviews" and "downloads_lower_bound" in app_metrics))):
                # Store collectors use one external ID per app, storefront and day.
                # A later refresh can legitimately report fewer ratings.
                conn.execute(
                    "UPDATE records SET occurred_at = ?, metrics_json = json_patch(COALESCE(metrics_json, '{}'), ?), "
                    "raw_json = json_patch(COALESCE(raw_json, '{}'), ?), body = COALESCE(NULLIF(?, ''), body) "
                    "WHERE id = ? AND data_type = 'app_metric' AND COALESCE(occurred_at, '') <= ?",
                    (payload["occurred_at"], json.dumps(payload["metrics"]), json.dumps(payload.get("raw") or {}),
                     payload.get("body"), existing["id"], payload["occurred_at"]),
                )
                return None
            if source_id == "community_site" and "body" in existing.keys():
                incoming_body = _resolve_body(payload)
                stored_body = clean_text(existing["body"])
                incoming_title = clean_text(payload.get("title"))
                stored_title = clean_text(existing["title"])
                title_only = not stored_body or stored_body == stored_title
                if (
                    incoming_body
                    and len(incoming_body) > len(stored_body)
                    and (title_only or len(incoming_body) >= len(stored_body) * 2)
                ):
                    conn.execute(
                        "UPDATE records SET body = ?, title = COALESCE(NULLIF(?, ''), title), "
                        "author = COALESCE(NULLIF(?, ''), author), occurred_at = COALESCE(?, occurred_at) WHERE id = ?",
                        (
                            incoming_body,
                            incoming_title,
                            clean_text(payload.get("author")),
                            payload.get("occurred_at"),
                            existing["id"],
                        ),
                    )
            # A record may predate thumbnail extraction.  Refresh only the
            # missing media field when a later sync has a usable cover, while
            # preserving the immutable content and dedupe semantics.
            incoming_metrics = payload.get("metrics") or {}
            thumbnail = incoming_metrics.get("thumbnail_url") or incoming_metrics.get("cover_url")
            if thumbnail:
                try:
                    stored_metrics = json.loads(existing["metrics_json"] or "{}")
                except (TypeError, ValueError):
                    stored_metrics = {}
                if not stored_metrics.get("thumbnail_url"):
                    stored_metrics["thumbnail_url"] = thumbnail
                    conn.execute(
                        "UPDATE records SET metrics_json = ? WHERE id = ?",
                        (json.dumps(stored_metrics, ensure_ascii=False), existing["id"]),
                    )
            return None
    return insert_record(conn, payload)


def _refresh_comu_reddit_post(conn: sqlite3.Connection, existing, payload: dict) -> None:
    """Prefer configured feed provenance and re-review when a fuller post arrives."""
    row = conn.execute("SELECT raw_json FROM records WHERE id=?", (existing["id"],)).fetchone()
    raw = json.loads(row["raw_json"] or "{}")
    incoming = payload.get("raw") or {}
    became_hub = bool(raw.get("query")) and incoming.get("collection_mode") == "official_hub"
    body = _resolve_body(payload)
    richer = len(body) > len(existing["body"] or "") and body != clean_text(payload.get("title"))
    if not (richer or became_hub):
        return
    if became_hub:
        raw = dict(incoming)
    raw.pop("comu_review", None)
    conn.execute("UPDATE records SET raw_json=?, body=?, title=? WHERE id=? AND raw_json IS ? AND body IS ?",
                 (json.dumps(raw, ensure_ascii=False), body if richer else existing["body"],
                  clean_text(payload.get("title")) or existing["title"], existing["id"], row["raw_json"], existing["body"]))


def record_to_dict(row: sqlite3.Row, *, include_sentiment_explanation: bool = True) -> dict:
    item = dict(row)
    item["topics"] = json.loads(item.pop("topics_json") or "[]")
    item["metrics"] = json.loads(item.pop("metrics_json") or "{}")
    item["raw"] = json.loads(item.pop("raw_json") or "{}")
    # Older social records stored the media URL only in the raw provider
    # payload.  Normalize it at read time so the card renderer can recover
    # their cover without requiring a full recollection.
    if not item["metrics"].get("thumbnail_url"):
        for key in ("thumbnail_url", "cover_url", "display_url", "display_uri", "thumbnail_src", "image_url", "media_url"):
            value = item["raw"].get(key)
            if isinstance(value, str) and value.strip():
                item["metrics"]["thumbnail_url"] = value.strip()
                break
    if (
        not item["metrics"].get("thumbnail_url")
        and (item.get("platform") == "youtube" or item.get("source_id") == "youtube_search")
    ):
        thumbnail = _youtube_thumbnail_from_url(item.get("url") or "")
        if thumbnail:
            item["metrics"]["thumbnail_url"] = thumbnail
    if not include_sentiment_explanation:
        return item
    analysis = analyze_text(f"{item.get('title') or ''} {item.get('body') or ''}")
    if item.get("sentiment") == analysis["sentiment"]:
        item["sentiment_explanation"] = analysis["sentiment_explanation"]
    else:
        item["sentiment_explanation"] = {
            "method": "采集源或导入数据",
            "reason": "该情绪标签由采集源或导入数据直接提供，当前记录未包含更详细的判定依据。",
            "positive_terms": [],
            "negative_terms": [],
            "negation_terms": [],
            "evidence": [],
        }
    return item
