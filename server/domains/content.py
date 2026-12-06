"""Records, VoC analysis + action workflow, and marketing summaries."""
from __future__ import annotations

import json
import re
import sqlite3
from bisect import bisect_right
from collections import Counter
from datetime import date, datetime, timedelta, timezone
import time

from fastapi import APIRouter, Depends, HTTPException

from .. import ai
from ..analysis_jobs import analysis_job
from ..community_summaries import cached_summaries, summarize_community_records
from ..marketing_insights import (
    EMPTY as MARKETING_EMPTY, content_examples, creator_data_analysis, grounded_findings,
    grounded_strategies, marketing_evidence, owned_copy_profiles, owned_strategy, rule_findings,
)
from ..connectors.publications import enrich_publication, publication_domain_hint, publication_needs_network
from ..nlp import VOC_ACTION_STATUSES, team_for_records
from ..records import insert_record, record_to_dict, upsert_ad_observation
from ..schemas import CommunitySummariesIn, ImportIn, RecordIn, VocActionIn, VocActionUpdate
from ..util import compact_key, new_id, utc_now
from ..voc_issues import analyze_issue
from .common import build_trend, community_post_views, get_conn, query_records, resolve_window

router = APIRouter(prefix="/api", tags=["content"])

_LEGACY_FIXED_PUBLICATION_TRAFFIC = {25_000, 80_000, 220_000, 500_000, 1_500_000, 5_000_000}
_MARKETING_OVERVIEW_CACHE: dict[tuple, tuple[float, dict]] = {}
_MARKETING_SUMMARY_TTL_SECONDS = 24 * 60 * 60
_MARKETING_REPORT_PREFIX = "marketing-overview:v4:"

VOC_SOURCE_CATALOG = (
    {"key": "sales_reviews", "label": "销售渠道评论", "description": "Amazon、独立站等销售平台的商品评论"},
    {"key": "marketing_videos", "label": "营销视频", "description": "品牌官方账号发布的 YouTube、TikTok 等视频内容"},
    {"key": "social_posts_comments", "label": "社交帖子与评论", "description": "社交媒体、社区和论坛中的帖子、回复与评论"},
    {"key": "creator_comments", "label": "红人视频与评论", "description": "红人达人发布的视频、帖子及其评论反馈"},
    {"key": "app_reviews", "label": "应用商店评论", "description": "App Store 等应用市场的用户评价"},
    {"key": "manual_feedback", "label": "手动反馈", "description": "人工录入或 CSV 导入的客服、访谈与线下反馈"},
)
VOC_SOURCE_KEYS = {item["key"] for item in VOC_SOURCE_CATALOG}
_VIDEO_PLATFORMS = {"youtube", "tiktok", "douyin", "bilibili", "vimeo", "kuaishou"}
_SALES_REVIEW_CHANNELS = {"amazon", "dtc", "other_ecom", "ecommerce", "sales", "retail"}

_P0_RULES = (
    ("safety", "设备或人身安全风险", "product_team", ("起火", "爆炸", "触电", "人身安全", "caught fire", "exploded", "electric shock", "burn hazard")),
    ("privacy_security", "隐私或账号安全风险", "experience_team", ("隐私泄露", "信息泄露", "账号被盗", "数据泄露", "privacy breach", "data breach", "account hacked")),
    ("data_loss", "用户数据不可逆丢失", "product_team", ("数据丢失", "录音丢失", "文件全部丢失", "data loss", "lost all recordings", "lost all my data")),
    ("billing", "未授权或重复扣款", "support_team", ("未授权扣款", "重复扣款", "恶意扣费", "unauthorized charge", "charged twice", "double charged")),
    ("outage", "大范围服务不可用", "experience_team", ("全局故障", "服务全面中断", "所有人都无法使用", "global outage", "service down for everyone", "system-wide outage")),
)


# ------------------------------------------------------------------- records
@router.get("/records")
def list_records(
    brand_id: str | None = None,
    product_id: str | None = None,
    dimension: str | None = None,
    channel: str | None = None,
    data_type: str | None = None,
    source_id: str | None = None,
    sentiment: str | None = None,
    intent: str | None = None,
    platform: str | None = None,
    link_id: str | None = None,
    publication_domain: str | None = None,
    publication_name: str | None = None,
    region: str | None = None,
    days: int | None = None,
    start_date: str | None = None,
    end_date: str | None = None,
    q: str | None = None,
    reddit_review_queue: bool = False,
    limit: int = 200,
    conn: sqlite3.Connection = Depends(get_conn),
):
    filters = {k: v for k, v in locals().items() if k not in {"conn", "limit"}}
    if product_id and channel == "creators":
        filters["product_id"] = None
        filters["matched_product_id"] = product_id
    records = query_records(conn, filters, limit=limit)
    if channel == "community":
        summaries = cached_summaries(conn, records, voice=False)
        for record in records:
            record["community_summary"] = summaries.get(record["id"])
    return {"records": records}


@router.post("/records/community-summaries")
def community_summaries(payload: CommunitySummariesIn, conn: sqlite3.Connection = Depends(get_conn)):
    return summarize_community_records(conn, payload.record_ids)


@router.post("/records", status_code=201)
def create_record(payload: RecordIn, conn: sqlite3.Connection = Depends(get_conn)):
    data = payload.model_dump()
    try:
        upsert_ad_observation(conn, data)
        record = insert_record(conn, data)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc))
    return record_to_dict(conn.execute("SELECT * FROM records WHERE id = ?", (record["id"],)).fetchone())


@router.post("/import", status_code=201)
def import_records(payload: ImportIn, conn: sqlite3.Connection = Depends(get_conn)):
    created = 0
    for row in payload.rows:
        if not isinstance(row, dict):
            continue
        row.setdefault("source_id", payload.source_id)
        if payload.brand_id:
            row.setdefault("brand_id", payload.brand_id)
        row.setdefault("dimension", "voc")
        try:
            upsert_ad_observation(conn, row)
            insert_record(conn, row)
            created += 1
        except ValueError:
            continue
    return {"created": created}


# --------------------------------------------------------------- VoC summary
def _voice_source_key(record: dict) -> str | None:
    dimension = (record.get("dimension") or "").lower()
    channel = (record.get("channel") or "").lower()
    source_id = (record.get("source_id") or "").lower()
    platform = (record.get("platform") or "").lower()
    data_type = (record.get("data_type") or "").lower()

    if dimension == "sales" and ("review" in source_id or "review" in data_type or channel in _SALES_REVIEW_CHANNELS):
        return "sales_reviews"

    if dimension in {"voc", "platform"} and (
        channel == "app" or "app_store" in source_id or platform in {"app_store", "google_play"}
    ):
        return "app_reviews"

    if dimension == "voc":
        if source_id in {"manual", "manual_csv"}:
            return "manual_feedback"
        if channel in _SALES_REVIEW_CHANNELS or source_id in {"amazon_reviews", "shopify_reviews", "sales_reviews"}:
            return "sales_reviews"
        return "manual_feedback"
    if dimension != "marketing":
        return None
    if channel == "creators":
        return "creator_comments"
    if channel == "community":
        return "social_posts_comments"
    if channel == "social":
        metrics = record.get("metrics") or {}
        content_type = str(metrics.get("content_type") or metrics.get("media_type") or "").lower()
        if platform in _VIDEO_PLATFORMS or content_type in {"video", "short_video", "reel"}:
            return "marketing_videos"
        return "social_posts_comments"
    return None


def _parse_voc_sources(value: str | None) -> set[str]:
    if not value:
        return set(VOC_SOURCE_KEYS)
    selected = {part.strip() for part in value.split(",") if part.strip()} & VOC_SOURCE_KEYS
    return selected or set(VOC_SOURCE_KEYS)


def _load_voice_records(conn: sqlite3.Connection, brand_id: str | None, start: str, end: str,
                        q: str | None = None, *, enrich: bool = True) -> list[dict]:
    base = {"brand_id": brand_id, "start_date": start, "end_date": end, "q": q}
    candidates: list[dict] = []
    for filters in (
        {**base, "dimension": "voc"},
        {**base, "dimension": "marketing", "channel": "social"},
        {**base, "dimension": "marketing", "channel": "community"},
        {**base, "dimension": "marketing", "channel": "creators"},
        {**base, "dimension": "platform", "channel": "app"},
    ):
        rows = query_records(conn, filters, limit=1000, include_sentiment_explanation=enrich)
        candidates.extend(rows)
        # High-volume app reviews can fill the shared VoC window before a
        # single sales review is returned. Keep both sales feeds represented.
        if filters.get("dimension") == "voc" and len(rows) == 1000:
            for source_id in ("amazon_reviews", "dtc_reviews"):
                candidates.extend(query_records(conn, {**filters, "source_id": source_id}, limit=1000,
                                                include_sentiment_explanation=enrich))

    records: list[dict] = []
    seen: set[str] = set()
    for record in candidates:
        if record.get("data_type") == "app_metric" and (
            record.get("source_id") in {"app_store_reviews", "google_play_reviews"}
            or str(record.get("platform") or "").lower() in {"app_store", "google_play"}
        ):
            continue
        source_key = _voice_source_key(record)
        record_id = str(record.get("id") or "")
        if not source_key or (record_id and record_id in seen):
            continue
        if record_id:
            seen.add(record_id)
        item = {**record, "voice_source": source_key}
        records.append(_enrich_voice_record(item) if enrich else item)
    return sorted(records, key=lambda item: item.get("occurred_at") or "", reverse=True)


def _source_catalog(records: list[dict]) -> list[dict]:
    catalog: list[dict] = []
    for item in VOC_SOURCE_CATALOG:
        source_records = [record for record in records if record.get("voice_source") == item["key"]]
        counts = Counter(record.get("sentiment") or "neutral" for record in source_records)
        topic_counts = Counter(topic for record in source_records for topic in (record.get("topics") or []))
        negative = counts.get("negative", 0)
        total = len(source_records)
        examples = [record for record in source_records if record["voice_issue"]["title"] and _is_issue_feedback(record, record["voice_issue"])]
        grouped_examples: dict[str, list[dict]] = {}
        for record in examples:
            grouped_examples.setdefault(record["voice_issue"]["key"], []).append(record)
        ranked_examples = sorted(grouped_examples.values(), key=lambda group: (len(group), not group[0]["voice_issue"]["key"].startswith("quote_")), reverse=True)[:2]
        if not ranked_examples:
            ranked_examples = [[record] for record in source_records if record["voice_issue"]["title"]][:1]
        source_examples = []
        for group in ranked_examples:
            issue = max((record["voice_issue"] for record in group), key=lambda issue: len(issue["summary"]))
            source_examples.append({**issue, "count": len(group)})
        catalog.append({
            **item,
            "count": total,
            "positive": counts.get("positive", 0),
            "neutral": counts.get("neutral", 0),
            "negative": negative,
            "negative_rate": round(negative / total, 4) if total else 0.0,
            "examples": source_examples,
            "summary": (source_examples[0]["summary"] or source_examples[0]["title"]) if source_examples else "",
            "problem_summary": source_examples[0]["summary"] if source_examples else "",
            "representative": source_examples[0]["evidence"]["excerpt"] if source_examples else "",
            "top_topics": [{"topic": topic, "count": count} for topic, count in topic_counts.most_common(3)],
            "hot_risk_count": sum(1 for record in source_records if record.get("hot_risk")),
        })
    return catalog


def _apply_cached_voice_summaries(conn: sqlite3.Connection, records: list[dict]) -> None:
    missing = [record for record in records if not record["voice_issue"]["summary"]]
    cached = cached_summaries(conn, missing, voice=True)
    for record in missing:
        result = cached.get(record["id"])
        if not result:
            continue
        issue = record["voice_issue"]
        issue["summary"] = record["problem_summary"] = record["feedback_summary"] = result["summary"]
        if issue["key"].startswith("quote_"):
            issue["title"] = result.get("headline") or result["summary"]


def _enrich_voice_record(record: dict) -> dict:
    """Add a readable summary and a transparent high-velocity risk signal."""
    metrics = record.get("metrics") or {}
    sentiment = record.get("sentiment") or "neutral"
    issue = analyze_issue(record)

    def metric_number(*keys: str) -> float:
        for key in keys:
            try:
                value = float(metrics.get(key) or 0)
            except (TypeError, ValueError):
                value = 0
            if value:
                return value
        return 0

    engagement = metric_number("engagement")
    comments = metric_number("comments", "replies")
    likes = metric_number("likes", "upvotes")
    interactions = max(engagement, comments + likes)
    occurred_at = record.get("occurred_at")
    age_hours = 9999.0
    if occurred_at:
        try:
            parsed = datetime.fromisoformat(str(occurred_at).replace("Z", "+00:00"))
            if parsed.tzinfo is None:
                parsed = parsed.replace(tzinfo=timezone.utc)
            age_hours = max(0.25, (datetime.now(timezone.utc) - parsed).total_seconds() / 3600)
        except (TypeError, ValueError):
            pass
    velocity = interactions / age_hours if interactions else 0.0
    hot_risk = sentiment == "negative" and ((age_hours <= 24 and interactions >= 20) or (age_hours <= 72 and interactions >= 50) or velocity >= 8)
    return {
        **record,
        "voice_issue": issue,
        "problem_summary": issue["summary"],
        "feedback_summary": issue["summary"],
        "highlight_terms": issue["evidence"]["highlights"],
        "interaction_count": int(interactions),
        "interaction_velocity": round(velocity, 2),
        "age_hours": round(age_hours, 1) if age_hours < 9999 else None,
        "hot_risk": hot_risk,
    }


def _representative_feedback(records: list[dict]) -> str:
    record = next((item for item in records if item.get("sentiment") == "negative"), records[0] if records else {})
    text = (record.get("body") or record.get("title") or "").strip()
    return text if len(text) <= 160 else f"{text[:157]}..."


def _p0_match(record: dict) -> tuple[str, str, str] | None:
    if record.get("sentiment") != "negative":
        return None
    text = f"{record.get('title') or ''} {record.get('body') or ''}".lower()
    for key, label, team, terms in _P0_RULES:
        for term in terms:
            lowered = term.lower()
            matched = bool(re.search(rf"\b{re.escape(lowered)}\b", text)) if lowered.isascii() else lowered in text
            if matched:
                return key, label, team
    return None


def _p0_summary(records: list[dict]) -> dict:
    grouped: dict[str, dict] = {}
    for record in records:
        matched = _p0_match(record)
        if not matched:
            continue
        key, label, team = matched
        grouped.setdefault(key, {"key": key, "label": label, "owner_team": team, "records": []})["records"].append(record)
    issues = []
    for group in grouped.values():
        items = group.pop("records")
        first = items[0]
        issues.append({
            **group,
            "count": len(items),
            "representative": _representative_feedback(items),
            "record_id": first.get("id"),
            "url": first.get("url"),
            "latest_at": first.get("occurred_at"),
            "source_keys": list(dict.fromkeys(item.get("voice_source") for item in items if item.get("voice_source"))),
        })
    issues.sort(key=lambda item: (item["count"], item.get("latest_at") or ""), reverse=True)
    return {"total": sum(item["count"] for item in issues), "issue_count": len(issues), "issues": issues}


def _impact_metrics(record: dict) -> dict[str, float]:
    metrics = record.get("metrics") or {}

    def number(*keys: str) -> float:
        for key in keys:
            try:
                value = float(str(metrics.get(key) or 0).replace(",", ""))
            except (TypeError, ValueError):
                value = 0
            if value:
                return value
        return 0

    comments = number("comments", "replies")
    likes = number("likes", "upvotes")
    try:
        record_interactions = float(record.get("interaction_count") or 0)
    except (TypeError, ValueError):
        record_interactions = 0
    return {
        "views": number("views", "view_count", "plays", "impressions"),
        "comments": comments,
        "interactions": max(number("engagement"), comments + likes, number("interaction_count"), record_interactions),
        "reach": number("reach", "estimated_reach", "monthly_traffic"),
        "velocity": float(record.get("interaction_velocity") or 0),
    }


def _relative_metric(value: float, values: list[float]) -> dict[str, float | int | None]:
    if value <= 0 or not values:
        return {"value": value, "percentile": None, "rank": None, "sample_size": len(values)}
    position = bisect_right(values, value)
    rank = 1 + len(values) - position
    percentile = position / len(values)
    return {
        "value": value,
        "percentile": round(percentile, 4),
        "rank": rank,
        "sample_size": len(values),
    }


_IMPACT_KEYS = ("views", "comments", "interactions", "reach", "velocity")


def _impact_comparison(records: list[dict]) -> dict[str, list[float]]:
    metrics = [_impact_metrics(record) for record in records]
    return {key: sorted(item[key] for item in metrics if item[key] > 0) for key in _IMPACT_KEYS}


def _issue_impact(records: list[dict], comparison_records: list[dict] | None = None,
                  *, comparison: dict[str, list[float]] | None = None) -> dict:
    negative_records = [record for record in records if record.get("sentiment") == "negative"]
    metrics = [_impact_metrics(record) for record in negative_records]
    comparison_records = comparison_records or records
    if comparison is None:
        comparison = _impact_comparison(comparison_records)
    maximum = {
        key: max((item[key] for item in metrics), default=0)
        for key in _IMPACT_KEYS
    }
    relative = {
        key: _relative_metric(maximum[key], comparison[key])
        for key in maximum
    }
    top_10 = [key for key, item in relative.items() if item["percentile"] is not None and item["percentile"] >= 0.9]
    top_25 = [key for key, item in relative.items() if item["percentile"] is not None and item["percentile"] >= 0.75]
    hot_risk = "velocity" in top_10 and any(
        (record.get("age_hours") or 9999) <= 72 for record in negative_records
    )
    high = bool(top_10)
    moderate = high or bool(top_25)
    return {
        **maximum,
        "relative": relative,
        "comparison_count": len(comparison_records or records),
        "hot_risk": hot_risk,
        "high": high,
        "moderate": moderate,
    }


def _issue_priority(records: list[dict], comparison_records: list[dict] | None = None, *, impact: dict | None = None) -> str:
    if any(_p0_match(record) for record in records):
        return "urgent"
    negative = sum(1 for record in records if record.get("sentiment") == "negative")
    complaints = sum(1 for record in records if record.get("intent") == "complaint")
    rate = negative / len(records) if records else 0.0
    impact = impact or _issue_impact(records, comparison_records)
    if impact["high"] or negative >= 5 or complaints >= 5 or (negative >= 3 and rate >= 0.5):
        return "high"
    if negative >= 2 or complaints >= 2:
        return "medium"
    return "low"


def _issue_priority_reason(impact: dict) -> str:
    if impact["high"]:
        details = []
        labels = {"views": "浏览", "comments": "评论/回复", "interactions": "互动", "reach": "触达", "velocity": "互动速度"}
        for key in ("views", "comments", "interactions", "reach", "velocity"):
            item = impact["relative"][key]
            if item["percentile"] is not None and item["percentile"] >= 0.9:
                top_percent = max(1, round((item["rank"] or 1) / max(item["sample_size"] or 1, 1) * 100))
                details.append(f"{labels[key]}排名前{top_percent}%（{int(impact[key]):,}）")
        if impact["hot_risk"]:
            details.append("短时间互动速度高")
        return f"负向内容在当前范围内的传播表现靠前：{'、'.join(details)}。"
    if impact["moderate"]:
        return "负向内容在当前范围内的传播表现高于多数帖子，已纳入相对影响评估。"
    return ""


def _is_issue_feedback(record: dict, issue: dict) -> bool:
    return record.get("sentiment") == "negative" or record.get("intent") in {"complaint", "request"} or (
        issue["key"] in {"dark_mode", "template_view", "folder_vocabulary", "shortcut_recording", "calendar_banner"}
    )


def _topic_breakdown(records: list[dict], comparison_records: list[dict] | None = None) -> list[dict]:
    issue_groups: dict[str, dict] = {}
    for record in records:
        topics = [str(topic) for topic in (record.get("topics") or []) if str(topic).strip()]
        issue = record.get("voice_issue") or analyze_issue(record)
        if not issue["title"]:
            continue
        group = issue_groups.setdefault(
            issue["key"], {"records": {}, "topics": set(), "teams": set()},
        )
        record_key = str(record.get("id") or f"record_{id(record)}")
        group["records"][record_key] = (record, issue)
        group["topics"].update(topics)
        for topic in topics:
            group["teams"].add(team_for_records([record], topic))

    out = []
    comparison_records = comparison_records or records
    comparison = _impact_comparison(comparison_records)
    team_order = {"marketing_team": 0, "support_team": 1, "product_team": 2, "experience_team": 3}
    for issue_key, group in issue_groups.items():
        entries = list(group["records"].values())
        items = [record for record, _ in entries]
        negative = sum(1 for r in items if r.get("sentiment") == "negative")
        candidates = [(record, issue) for record, issue in entries if _is_issue_feedback(record, issue)]
        if not candidates:
            continue
        topics = sorted(group["topics"])
        suggested_teams = sorted(group["teams"], key=lambda team: (team_order.get(team, 99), team))
        source_counts = Counter(item.get("voice_source") for item in items if item.get("voice_source"))
        candidates.sort(key=lambda entry: (entry[0].get("sentiment") == "negative", len(entry[1]["summary"])), reverse=True)
        evidence = []
        seen_text = set()
        for _, issue in candidates:
            quote = issue["evidence"]
            normalized = " ".join(quote["text"].casefold().split())
            if normalized and normalized not in seen_text:
                evidence.append(quote)
                seen_text.add(normalized)
            if len(evidence) == 3:
                break
        representative = evidence[0] if evidence else {}
        lead_issue = candidates[0][1]
        impact = _issue_impact(items, comparison_records, comparison=comparison)
        out.append({
            "id": issue_key,
            "title": lead_issue["title"],
            "topic": topics[0] if topics else None,
            "topics": topics,
            "total": len(items),
            "negative": negative,
            "negative_rate": round(negative / len(items), 4) if items else 0.0,
            "suggested_team": suggested_teams[0] if suggested_teams else team_for_records(items),
            "suggested_teams": suggested_teams,
            "priority": _issue_priority(items, comparison_records, impact=impact),
            "priority_reason": _issue_priority_reason(impact),
            "impact": impact,
            "evidence": evidence,
            "representative": representative.get("excerpt"),
            "representative_url": representative.get("url") if representative.get("url_kind") in {"review", "source"} else None,
            "representative_record_id": representative.get("record_id"),
            "problem_summary": lead_issue["summary"],
            "source_keys": [key for key, _ in source_counts.most_common(3)],
            "latest_at": max((item.get("occurred_at") or "" for item in items), default=""),
        })
    priorities = {"urgent": 3, "high": 2, "medium": 1, "low": 0}
    return sorted(out, key=lambda item: (priorities[item["priority"]], item["negative"], item["total"], item["latest_at"]), reverse=True)[:10]


def _channel_breakdown(records: list[dict]) -> list[dict]:
    counts = Counter(r.get("voice_source") or "unknown" for r in records)
    negatives = Counter(r.get("voice_source") or "unknown" for r in records if r.get("sentiment") == "negative")
    out = []
    for source_key, total in counts.items():
        negative = negatives.get(source_key, 0)
        out.append({
            "source_key": source_key,
            "total": total,
            "negative": negative,
            "negative_rate": round(negative / total, 4) if total else 0.0,
        })
    return sorted(out, key=lambda item: item["total"], reverse=True)


def _build_alerts(records: list[dict], topics: list[dict]) -> list[dict]:
    alerts = []
    for topic in topics:
        if topic["negative"] >= 2:
            alerts.append({
                "id": f"topic_{topic['id']}",
                "type": "topic",
                "label": f"{topic['title']} · {topic['negative']} 条负向反馈",
                "severity": "high" if topic["negative_rate"] >= 0.4 else "medium",
                "priority": topic["priority"],
                "suggested_team": topic["suggested_team"],
            })
    products = Counter(r.get("product_id") for r in records if r.get("sentiment") == "negative" and r.get("product_id"))
    for product_id, count in products.items():
        if count >= 2:
            alerts.append({
                "id": f"product_{product_id}",
                "type": "product",
                "label": f"产品负向反馈 {count} 条",
                "severity": "high",
                "product_id": product_id,
            })
    return alerts[:12]


@router.get("/voc/summary")
def voc_summary(
    brand_id: str | None = None,
    days: int = 30,
    start_date: str | None = None,
    end_date: str | None = None,
    q: str | None = None,
    sources: str | None = None,
    conn: sqlite3.Connection = Depends(get_conn),
):
    start, end = resolve_window(days, start_date, end_date)
    all_records = _load_voice_records(conn, brand_id, start, end, q)
    _apply_cached_voice_summaries(conn, all_records)
    selected_sources = _parse_voc_sources(sources)
    records = [record for record in all_records if record.get("voice_source") in selected_sources]
    total = len(records)
    negative = sum(1 for r in records if r.get("sentiment") == "negative")
    positive = sum(1 for r in records if r.get("sentiment") == "positive")
    actions = conn.execute(
        "SELECT status FROM voc_actions WHERE (? IS NULL OR brand_id = ?)",
        (brand_id, brand_id),
    ).fetchall()
    closed = sum(1 for a in actions if a["status"] in {"resolved", "closed"})
    topics = _topic_breakdown(records, records)
    return {
        "totals": {
            "total": total,
            "negative": negative,
            "positive": positive,
            "neutral": total - negative - positive,
            "negative_rate": round(negative / total, 4) if total else 0.0,
        },
        "trend": build_trend(records, start, end),
        "channels": _channel_breakdown(records),
        "source_catalog": _source_catalog(all_records),
        "selected_sources": sorted(selected_sources),
        "topics": topics,
        "alerts": _build_alerts(records, topics),
        "p0": _p0_summary(records),
        "actions": {
            "total": len(actions),
            "open": len(actions) - closed,
            "closed": closed,
            "closure_rate": round(closed / len(actions), 4) if actions else 0.0,
        },
    }


@router.get("/voc/records")
def voc_records(
    brand_id: str | None = None,
    days: int = 30,
    start_date: str | None = None,
    end_date: str | None = None,
    q: str | None = None,
    sources: str | None = None,
    sentiment: str | None = None,
    limit: int = 40,
    conn: sqlite3.Connection = Depends(get_conn),
):
    start, end = resolve_window(days, start_date, end_date)
    selected_sources = _parse_voc_sources(sources)
    records = [
        record
        for record in _load_voice_records(conn, brand_id, start, end, q)
        if record.get("voice_source") in selected_sources and (not sentiment or record.get("sentiment") == sentiment)
    ]
    page = records[:max(1, min(limit, 200))]
    _apply_cached_voice_summaries(conn, page)
    return {"records": page}


def prepare_voice_summaries(conn: sqlite3.Connection, brand_id: str) -> None:
    """Prepare issues, source examples and feedback on the default seven-day view."""
    from .common import weekly_summary_window

    start, end = weekly_summary_window()
    records = _load_voice_records(conn, brand_id, start, end)
    _apply_cached_voice_summaries(conn, records)
    ids = [topic["representative_record_id"] for topic in _topic_breakdown(records)
           if not topic["problem_summary"]]
    ids.extend(example["evidence"]["record_id"] for source in _source_catalog(records)
               for example in source["examples"] if not example["summary"])
    ids.extend(record["id"] for record in records[:40]
               if not record["voice_issue"]["summary"] and record["voice_issue"]["evidence"]["text"])
    # The marketing community feed can include posts outside the top VoC issues.
    community = [r for r in records if r.get("channel") == "community"][:12]
    prepared = cached_summaries(conn, community, voice=False)
    ids.extend(r["id"] for r in community if r["id"] not in prepared)
    ids = list(dict.fromkeys(rid for rid in ids if rid))
    for start_index in range(0, len(ids), 6):
        results = summarize_community_records(conn, ids[start_index:start_index + 6], voice=True)["summaries"]
        if all(item["status"] in {"unconfigured", "error"} for item in results.values()):
            break


@router.post("/voc/record-summaries")
def voc_record_summaries(payload: CommunitySummariesIn, conn: sqlite3.Connection = Depends(get_conn)):
    return summarize_community_records(conn, payload.record_ids, voice=True)


# --------------------------------------------------------------- VoC actions
def action_to_dict(row: sqlite3.Row) -> dict:
    item = dict(row)
    item.pop("raw_json", None)
    return item


@router.get("/voc/actions")
def list_actions(brand_id: str | None = None, conn: sqlite3.Connection = Depends(get_conn)):
    rows = conn.execute(
        "SELECT * FROM voc_actions WHERE (? IS NULL OR brand_id = ?) ORDER BY created_at DESC",
        (brand_id, brand_id),
    ).fetchall()
    return {"actions": [action_to_dict(r) for r in rows]}


@router.post("/voc/actions", status_code=201)
def create_action(payload: VocActionIn, conn: sqlite3.Connection = Depends(get_conn)):
    now = utc_now()
    action_id = new_id()
    owner = payload.owner_team
    if not owner and payload.record_id:
        record = conn.execute("SELECT * FROM records WHERE id = ?", (payload.record_id,)).fetchone()
        if record:
            owner = team_for_records([record_to_dict(record)])
    conn.execute(
        """
        INSERT INTO voc_actions (id, record_id, brand_id, title, description, owner_team,
            priority, status, product, topic, due_at, created_at, updated_at)
        VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        """,
        (
            action_id, payload.record_id, payload.brand_id, payload.title, payload.description,
            owner or "marketing_team", payload.priority, payload.status, payload.product,
            payload.topic, payload.due_at, now, now,
        ),
    )
    return action_to_dict(conn.execute("SELECT * FROM voc_actions WHERE id = ?", (action_id,)).fetchone())


@router.put("/voc/actions/{action_id}")
def update_action(action_id: str, payload: VocActionUpdate, conn: sqlite3.Connection = Depends(get_conn)):
    existing = conn.execute("SELECT * FROM voc_actions WHERE id = ?", (action_id,)).fetchone()
    if not existing:
        raise HTTPException(status_code=404, detail="Action not found")
    data = payload.model_dump(exclude_none=True)
    if "status" in data and data["status"] not in VOC_ACTION_STATUSES:
        raise HTTPException(status_code=400, detail="Invalid status")
    closed_at = existing["closed_at"]
    if data.get("status") in {"resolved", "closed"} and not closed_at:
        closed_at = utc_now()
    fields = {**dict(existing), **data, "closed_at": closed_at, "updated_at": utc_now()}
    conn.execute(
        """
        UPDATE voc_actions SET title = ?, description = ?, owner_team = ?, priority = ?,
            status = ?, due_at = ?, closed_at = ?, updated_at = ? WHERE id = ?
        """,
        (
            fields["title"], fields["description"], fields["owner_team"], fields["priority"],
            fields["status"], fields["due_at"], fields["closed_at"], fields["updated_at"], action_id,
        ),
    )
    return action_to_dict(conn.execute("SELECT * FROM voc_actions WHERE id = ?", (action_id,)).fetchone())


@router.delete("/voc/actions/{action_id}")
def delete_action(action_id: str, conn: sqlite3.Connection = Depends(get_conn)):
    conn.execute("DELETE FROM voc_actions WHERE id = ?", (action_id,))
    return {"deleted": action_id}


def _ad_duration_days(started_at: str | None, stopped_at: str | None, end_at: str | None) -> float | None:
    if not started_at or not (stopped_at or end_at):
        return None
    try:
        start = datetime.fromisoformat(str(started_at).replace("Z", "+00:00"))
        end = datetime.fromisoformat(str(stopped_at or end_at).replace("Z", "+00:00"))
        if start.tzinfo is None: start = start.replace(tzinfo=timezone.utc)
        if end.tzinfo is None: end = end.replace(tzinfo=timezone.utc)
        return round(max(0.0, (end - start).total_seconds() / 86400), 1)
    except (TypeError, ValueError):
        return None


def _ad_format(source, raw, snapshot, thumbnail_url, video_url):
    if source in {"google_ads", "google"}:
        # SearchCreatives field 4 is the creative format. Even text ads have
        # screenshot thumbnails, so thumbnail presence is not format evidence.
        item = raw.get("google_item")
        code = item.get("4") if isinstance(item, dict) else raw.get("creative_type")
        return {"1": "text", "2": "image", "3": "video"}.get(str(code), "video" if video_url else "unknown")
    display = str(snapshot.get("display_format") or "").upper()
    if display == "VIDEO" or video_url:
        return "video"
    if display == "TEXT":
        return "text"
    if display == "IMAGE" or thumbnail_url:
        return "image"
    return "unknown"


def _ad_entity_dict(row: sqlite3.Row) -> dict:
    item = dict(row)
    for key in ("publisher_platforms_json", "link_urls_json", "raw_json"):
        target = key.removesuffix("_json")
        try: item[target] = json.loads(item.pop(key) or ("{}" if key == "raw_json" else "[]"))
        except (TypeError, ValueError): item[target] = {} if key == "raw_json" else []
    raw = item.get("raw") if isinstance(item.get("raw"), dict) else {}
    snapshot = raw.get("snapshot") if isinstance(raw.get("snapshot"), dict) else {}
    media_items: list[dict] = []
    for key in ("cards", "images", "videos", "extra_images", "extra_videos"):
        values = snapshot.get(key) or []
        if isinstance(values, list):
            media_items.extend(value for value in values if isinstance(value, dict))
    thumbnail_url = raw.get("thumbnail_url")
    video_url = raw.get("video_url")
    for media in media_items:
        thumbnail_url = thumbnail_url or media.get("resized_image_url") or media.get("original_image_url") or media.get("video_preview_image_url")
        video_url = video_url or media.get("video_hd_url") or media.get("video_sd_url")
    link_urls = item.get("link_urls")
    landing_url = link_urls[0] if isinstance(link_urls, list) and link_urls else None
    if not landing_url:
        # Google Transparency payloads keep the destination in the raw
        # snapshot as well.  This fallback also makes older entities visible
        # before their next lifecycle refresh repopulates link_urls_json.
        landing_url = raw.get("landing_url") or raw.get("ad_landing_url")
        if not landing_url:
            preview_fields = raw.get("preview_fields")
            if isinstance(preview_fields, dict):
                landing_url = (
                    preview_fields.get("destination_url")
                    or preview_fields.get("final_url")
                    or preview_fields.get("visible_url")
                )
    ad_format = _ad_format(item.get("source_id"), raw, snapshot, thumbnail_url, video_url)
    body = item.get("creative_body")
    # Older Google rows store a synthetic image label when copy was absent.
    # Keep the stored hash stable for lifecycle tracking.
    if item.get("source_id") == "google_ads" and re.fullmatch(r"图片素材 · 创意 [^\s]+(?: · 类型 \d+)?", body or ""):
        body = None
    item.update({
        "source": item.get("source_id"), "source_ad_id": item.get("ad_external_id"),
        "advertiser_name": item.get("page_name"), "body": body, "creative_format": ad_format,
        "delivery_start": item.get("started_at"), "delivery_stop": item.get("stopped_at"),
        "first_seen": item.get("first_seen_at"), "last_seen": item.get("last_seen_at"),
        "status": "active" if item.get("active_status") == "active" else "stopped",
        "platforms": item.get("publisher_platforms") or [],
        "creative_url": thumbnail_url or item.get("snapshot_url"),
        "thumbnail_url": thumbnail_url,
        "media_url": thumbnail_url or video_url,
        "video_url": video_url,
        "landing_url": landing_url,
        "spend": raw.get("spend"), "impressions": raw.get("impressions"), "reach": raw.get("reach"),
    })
    item["duration_days"] = _ad_duration_days(item.get("started_at"), item.get("stopped_at"), item.get("last_seen_at"))
    item["persistence_score"] = round(min(100.0, max(0.0, float(item.get("duration_days") or 0) / 30.0 * 100.0)), 1)
    item["evidence_level"] = "B" if item.get("spend") or item.get("impressions") or item.get("reach") else "C"
    return item


@router.get("/marketing/ads")
def marketing_ads(brand_id: str | None = None, days: int = 30, start_date: str | None = None, end_date: str | None = None, platform: str | None = None, source: str | None = None, status: str | None = None, q: str | None = None, limit: int = 100, conn: sqlite3.Connection = Depends(get_conn), compact: bool = False, creative_format: str = "all", sort: str = "recent"):
    start, end = resolve_window(days, start_date, end_date)
    where = ["brand_id = ?", "date(first_seen_at) <= date(?)", "date(COALESCE(stopped_at, last_seen_at)) >= date(?)"]
    params: list[object] = [brand_id, end, start]
    if platform: where += ["platform = ?"]; params.append(platform)
    if status == "new": where.append("date(first_seen_at) BETWEEN date(?) AND date(?)"); params += [start, end]
    elif status in {"active", "inactive", "stopped"}: where.append("active_status = ?"); params.append("inactive" if status == "stopped" else status)
    if source: where.append("source_id = ?"); params.append(source)
    if q: where.append("(page_name LIKE ? OR creative_body LIKE ?)"); params += [f"%{q}%", f"%{q}%"]
    formats = {"visual": {"image", "video"}, "image": {"image"}, "video": {"video"}, "text": {"text"}, "unknown": {"unknown"}}
    if creative_format != "all" and creative_format not in formats:
        raise HTTPException(400, "Unknown creative format")
    # Persistence score increases monotonically with duration and caps at 100.
    # For tied scores, prefer the longer running creative.
    order = "last_seen_at DESC, id"
    if sort in {"duration", "score"}:
        order = "julianday(COALESCE(stopped_at, last_seen_at)) - julianday(started_at) DESC, " + order
    query = f"SELECT * FROM visible_ad_entities WHERE {' AND '.join(where)} ORDER BY {order}"
    cap = max(1, min(limit, 1000))
    if creative_format == "all":
        query += " LIMIT ?"
        params.append(cap)
    ads = []
    for row in conn.execute(query, params):
        ad = _ad_entity_dict(row)
        if creative_format != "all" and ad["creative_format"] not in formats[creative_format]:
            continue
        if compact:
            ad.pop("raw", None)
        ads.append(ad)
        if len(ads) >= cap:
            break
    duplicate_counts = Counter(
        str(item.get("creative_hash"))
        for item in ads
        if item.get("creative_hash")
    )
    for item in ads:
        item["duplicate_count"] = duplicate_counts.get(str(item.get("creative_hash")), 1) if item.get("creative_hash") else 1
    if compact:
        card_fields = (
            "id", "source", "source_ad_id", "advertiser_name", "status", "body",
            "platform", "platforms", "country", "countries", "variants",
            "snapshot_url", "thumbnail_url", "media_url", "video_url", "landing_url", "creative_url", "creative_format",
            "delivery_start", "delivery_stop", "first_seen", "last_seen",
            "duration_days", "persistence_score", "duplicate_count",
        )
        ads = [{key: ad[key] for key in card_fields if key in ad} for ad in ads]
    return {"ads": ads, "start_date": start, "end_date": end}


@router.get("/marketing/ads/summary")
@router.get("/marketing/ads-summary")
def marketing_ads_summary(brand_id: str | None = None, days: int = 30, start_date: str | None = None, end_date: str | None = None, conn: sqlite3.Connection = Depends(get_conn)):
    start, end = resolve_window(days, start_date, end_date)
    rows = conn.execute("SELECT * FROM visible_ad_entities WHERE brand_id = ? AND date(first_seen_at) <= date(?) AND date(COALESCE(stopped_at, last_seen_at)) >= date(?) ORDER BY last_seen_at DESC", (brand_id, end, start)).fetchall()
    ads = [_ad_entity_dict(row) for row in rows]
    active = [a for a in ads if a.get("active_status") == "active"]
    durations = [a["duration_days"] for a in ads if a.get("duration_days") is not None]
    daily = [dict(row) for row in conn.execute("SELECT observed_date AS date, COUNT(*) AS total, SUM(CASE WHEN active_status = 'active' THEN 1 ELSE 0 END) AS active FROM visible_ad_snapshots WHERE brand_id = ? AND date(observed_date) BETWEEN date(?) AND date(?) GROUP BY observed_date ORDER BY observed_date", (brand_id, start, end)).fetchall()]
    new_by_day = Counter(str(a.get("first_seen_at") or "")[:10] for a in ads)
    stopped_by_day = Counter(str(a.get("stopped_at") or "")[:10] for a in ads if a.get("stopped_at"))
    for point in daily: point["new"] = new_by_day.get(point.get("date"), 0); point["stopped"] = stopped_by_day.get(point.get("date"), 0)
    events = conn.execute("SELECT event_type, event_at, COUNT(*) AS total FROM visible_ad_events WHERE brand_id = ? AND date(event_at) BETWEEN date(?) AND date(?) GROUP BY event_type, event_at ORDER BY event_at DESC LIMIT 8", (brand_id, start, end)).fetchall()
    return {"total": len(ads), "active": len(active), "active_ads": len(active), "inactive": len(ads)-len(active), "stopped_ads": len(ads)-len(active), "new_ads": sum(1 for a in ads if str(a.get("first_seen_at") or "")[:10] >= start), "avg_duration_days": round(sum(durations)/len(durations), 1) if durations else None, "avg_lifetime_days": round(sum(durations)/len(durations), 1) if durations else None, "persistence_score": round(sum(a.get("persistence_score", 0) for a in ads)/len(ads), 1) if ads else 0, "evidence_level": "B" if any(a.get("evidence_level") == "B" for a in ads) else "C", "by_source": [{"source": k, "source_id": k, "total": v} for k,v in Counter(a.get("source") or "unknown" for a in ads).most_common()], "by_platform": [{"platform": k, "total": v} for k,v in Counter(a.get("platform") or "unknown" for a in ads).most_common()], "by_page": [{"page_name": k, "total": v} for k,v in Counter(a.get("page_name") or "unknown" for a in ads).most_common(12)], "by_status": [{"status": "active", "total": len(active)}, {"status": "stopped", "total": len(ads)-len(active)}], "alerts": [{"id": f"{r['event_type']}-{r['event_at']}", "type": r["event_type"], "title": f"{r['event_type']} {r['total']} 条", "detail": "来自广告库的生命周期或素材变化事件", "detected_at": r["event_at"]} for r in events], "trend": daily, "start_date": start, "end_date": end}


# ----------------------------------------------------------- marketing summary
def _subchannel_label(record: dict) -> tuple[str, str]:
    """Group a community record under (platform, sub-channel) e.g. ('reddit','r/PLAUDAI')."""
    platform = record.get("platform") or "unknown"
    metrics = record.get("metrics") or {}
    sub = metrics.get("subreddit")
    if sub:
        return platform, f"r/{sub}"
    scope = metrics.get("scope")
    if isinstance(scope, str) and scope.startswith("subreddit:"):
        return platform, f"r/{scope.split(':', 1)[1]}"
    # self-hosted / others: fall back to the URL host as the sub-channel identity
    url = record.get("url") or ""
    host = ""
    if "://" in url:
        host = url.split("://", 1)[1].split("/", 1)[0].replace("www.", "")
    return platform, host or platform


def _by_subchannel(records: list[dict]) -> list[dict]:
    """Aggregate per platform with per-sub-channel breakdown + posts/replies split."""
    groups: dict[str, dict] = {}
    for r in records:
        platform, sub = _subchannel_label(r)
        is_reply = r.get("data_type") == "community_reply"
        grp = groups.setdefault(platform, {"platform": platform, "total": 0, "posts": 0, "replies": 0, "subchannels": {}})
        grp["total"] += 1
        grp["posts"] += 0 if is_reply else 1
        grp["replies"] += 1 if is_reply else 0
        node = grp["subchannels"].setdefault(sub, {"key": sub, "total": 0, "posts": 0, "replies": 0})
        node["total"] += 1
        node["posts"] += 0 if is_reply else 1
        node["replies"] += 1 if is_reply else 0
    out = []
    for grp in groups.values():
        grp["subchannels"] = sorted(grp["subchannels"].values(), key=lambda x: x["total"], reverse=True)
        out.append(grp)
    return sorted(out, key=lambda g: g["total"], reverse=True)


@router.get("/marketing/summary")
def marketing_summary(
    brand_id: str | None = None,
    channel: str | None = None,
    platform: str | None = None,
    link_id: str | None = None,
    days: int = 30,
    start_date: str | None = None,
    end_date: str | None = None,
    conn: sqlite3.Connection = Depends(get_conn),
):
    start, end = resolve_window(days, start_date, end_date)
    records = query_records(
        conn, {"brand_id": brand_id, "dimension": "marketing", "channel": channel, "start_date": start,
               "end_date": end, "link_id": link_id, "platform": platform}, limit=1000
    )
    by_channel = Counter(r.get("channel") or "unknown" for r in records)
    by_platform = Counter(r.get("platform") or "unknown" for r in records)
    if channel == "creators":
        for platform in ("youtube", "instagram", "tiktok", "x"):
            by_platform.setdefault(platform, 0)
    by_source = Counter(r.get("source_id") or "unknown" for r in records)
    coverage = Counter((r.get("metrics") or {}).get("coverage_type") for r in records if (r.get("metrics") or {}).get("coverage_type"))
    posts = sum(1 for r in records if r.get("data_type") != "community_reply")
    replies = sum(1 for r in records if r.get("data_type") == "community_reply")
    community_views = [views for r in records if (views := community_post_views(r)) is not None]
    social_totals = {"views": 0, "likes": 0, "comments": 0, "engagement": 0}
    for record in records:
        metrics = record.get("metrics") or {}
        for key in social_totals:
            try:
                social_totals[key] += int(metrics.get(key) or 0)
            except (TypeError, ValueError):
                pass

    publication_names: dict[str, str] = {}
    publication_name_keys: dict[str, str] = {}
    publication_name_counts: Counter = Counter()
    for record in records:
        metrics = record.get("metrics") or {}
        domain = str(metrics.get("publication_domain") or "").strip().lower()
        if record.get("channel") != "media":
            continue
        name = record.get("platform") or domain or "Unknown publication"
        name_key = compact_key(name)
        publication_name_keys.setdefault(name_key, name)
        publication_name_counts[name_key] += 1
        if domain:
            publication_names.setdefault(domain, name)

    domain_hints: dict[str, str] = {}
    for row in conn.execute("SELECT domain, name FROM publications").fetchall():
        key = compact_key(row["name"])
        if key in publication_name_keys:
            domain_hints.setdefault(key, row["domain"])
    for key, name in publication_name_keys.items():
        hinted_domain = domain_hints.get(key) or publication_domain_hint(name)
        if hinted_domain:
            publication_names.setdefault(hinted_domain, name)

    current_publications: dict[str, dict] = {}
    network_refresh_budget = 10
    ranked_publication_names = sorted(
        publication_names.items(),
        key=lambda item: publication_name_counts[compact_key(item[1])],
        reverse=True,
    )
    for domain, name in ranked_publication_names:
        needs_network = publication_needs_network(conn, domain)
        allow_network = not needs_network or network_refresh_budget > 0
        if needs_network and allow_network:
            network_refresh_budget -= 1
        current_publications[domain] = enrich_publication(conn, name, domain, allow_network=allow_network)
    current_publications_by_name: dict[str, dict] = {}
    for publication in current_publications.values():
        current_publications_by_name.setdefault(compact_key(publication.get("name")), publication)
        current_publications_by_name.setdefault(compact_key(publication.get("domain")), publication)

    by_tier: Counter = Counter()
    by_country: Counter = Counter()
    sov: Counter = Counter()
    publications: dict[str, dict] = {}
    total_reach = 0
    total_ave = 0
    for r in records:
        m = r.get("metrics") or {}
        domain = str(m.get("publication_domain") or "").strip().lower()
        record_name = r.get("platform") or domain or "Unknown publication"
        current_publication = None
        if r.get("channel") == "media":
            current_publication = current_publications.get(domain) or current_publications_by_name.get(compact_key(record_name))
            if current_publication and not domain:
                domain = current_publication.get("domain") or ""
        media_tier = (current_publication or {}).get("tier") or m.get("media_tier")
        country = (current_publication or {}).get("country") or m.get("country")
        if media_tier:
            by_tier[media_tier] += 1
        if country:
            by_country[country] += 1
        if r.get("channel") != "media":
            try:
                total_reach += int(m.get("monthly_traffic") or m.get("estimated_reach") or 0)
            except (TypeError, ValueError):
                pass
        try:
            total_ave += int(m.get("ave") or 0)
        except (TypeError, ValueError):
            pass
        if r.get("channel") == "media":
            name = (current_publication or {}).get("name") or record_name
            key = domain or name
            publication = publications.setdefault(key, {
                "name": name,
                "domain": domain,
                "total": 0,
                "monthly_traffic": int((current_publication or {}).get("est_monthly_traffic") or 0),
                "traffic_lower": int((current_publication or {}).get("traffic_lower") or m.get("traffic_lower") or 0),
                "traffic_upper": int((current_publication or {}).get("traffic_upper") or m.get("traffic_upper") or 0),
                "popularity_rank": (current_publication or {}).get("popularity_rank") or m.get("popularity_rank"),
                "traffic_source": (current_publication or {}).get("source") or m.get("traffic_source") or "historical",
                "traffic_confidence": (current_publication or {}).get("traffic_confidence") or m.get("traffic_confidence") or "low",
                "traffic_as_of": (current_publication or {}).get("traffic_as_of") or m.get("traffic_as_of") or "",
                "authority": int((current_publication or {}).get("authority") or 0),
                "tier": media_tier or "unknown",
                "country": country or "",
            })
            publication["total"] += 1
            if current_publication is None:
                for field in ("monthly_traffic", "estimated_reach"):
                    try:
                        candidate = int(m.get(field) or 0)
                        if candidate not in _LEGACY_FIXED_PUBLICATION_TRAFFIC:
                            publication["monthly_traffic"] = max(publication["monthly_traffic"], candidate)
                    except (TypeError, ValueError):
                        pass
                try:
                    publication["authority"] = max(publication["authority"], int(m.get("authority") or 0))
                except (TypeError, ValueError):
                    pass
                if publication["monthly_traffic"] <= 0:
                    publication["traffic_source"] = "unavailable"
                    publication["traffic_confidence"] = "low"
        sov[r.get("platform") or "unknown"] += 1
    sov_total = sum(sov.values()) or 1

    total_reach += sum(int(item.get("monthly_traffic") or 0) for item in publications.values())

    return {
        "total": len(records),
        "posts": posts,
        "replies": replies,
        "total_community_views": sum(community_views) if community_views else None,
        **({"creator_analysis": creator_data_analysis(records)} if channel == "creators" else {}),
        "community_view_records": len(community_views),
        "total_views": social_totals["views"],
        "total_likes": social_totals["likes"],
        "total_comments": social_totals["comments"],
        "total_engagement": social_totals["engagement"],
        "engagement_rate": round(social_totals["engagement"] / social_totals["views"], 6)
        if social_totals["views"]
        else None,
        "total_reach": total_reach,
        "total_ave": total_ave,
        "by_channel": [{"channel": k, "total": v} for k, v in by_channel.most_common()],
        "by_platform": [{"platform": k, "total": v} for k, v in by_platform.most_common(12)],
        "by_source": [{"source_id": k, "total": v} for k, v in by_source.most_common()],
        "by_publication": sorted(publications.values(), key=lambda item: (-item["total"], item["name"].lower())),
        "by_subchannel": _by_subchannel(records),
        "by_tier": [{"tier": k, "total": v} for k, v in by_tier.most_common()],
        "by_country": [{"country": k, "total": v} for k, v in by_country.most_common(12)],
        "share_of_voice": [
            {"platform": k, "total": v, "share": round(v / sov_total, 4)}
            for k, v in sov.most_common(8)
        ],
        "coverage_types": [{"type": k, "total": v} for k, v in coverage.most_common()],
        "trend": build_trend(records, start, end),
        "recent": records[:50],
    }


# -------------------------------------------------------- marketing overview
def _marketing_number(value: object) -> float:
    try:
        return float(value or 0)
    except (TypeError, ValueError):
        return 0.0


def _marketing_delta(current: object, previous: object) -> dict:
    if current is None:
        return {"value": None, "previous": previous, "delta": None, "delta_pct": None}
    current_value = _marketing_number(current)
    previous_value = _marketing_number(previous)
    delta = current_value - previous_value
    return {
        "value": current,
        "previous": previous,
        "delta": round(delta, 2),
        "delta_pct": None if previous_value == 0 else round(delta / abs(previous_value) * 100, 1),
    }


def _marketing_status(conn: sqlite3.Connection, brand_id: str, channel: str, has_data: bool) -> str:
    if has_data:
        return "ready"
    try:
        configured = conn.execute(
            "SELECT COUNT(*) AS c FROM links WHERE brand_id = ? AND dimension = 'marketing' AND channel = ? AND status = 'active'",
            (brand_id, channel),
        ).fetchone()["c"]
    except sqlite3.OperationalError:
        configured = 0
    if not configured:
        sources = {"media": ("google_news",), "ads": ("google_ads", "meta_ads"),
                   "community": ("reddit_search", "community_site"),
                   "creators": ("youtube_search", "instagram_listening", "tiktok_listening", "x_search")}
        source_ids = sources.get(channel, ())
        if source_ids:
            slots = ",".join("?" for _ in source_ids)
            try:
                configured = conn.execute(f"SELECT 1 FROM source_brand_runs WHERE brand_id=? AND source_id IN ({slots}) LIMIT 1",
                                          (brand_id, *source_ids)).fetchone()
            except sqlite3.OperationalError:
                pass
    return "configured_no_data" if configured else "empty"


def _marketing_channel_snapshot(conn: sqlite3.Connection, brand_id: str, channel: str, start: str, end: str, *, with_examples: bool = False) -> dict:
    records = query_records(
        conn,
        {"brand_id": brand_id, "dimension": "marketing", "channel": channel, "start_date": start, "end_date": end},
        limit=5000, include_sentiment_explanation=False,
    )
    totals = {"views": 0, "likes": 0, "comments": 0, "engagement": 0}
    for record in records:
        metrics = record.get("metrics") or {}
        for key in totals:
            totals[key] += int(_marketing_number(metrics.get(key)))
    posts = sum(1 for record in records if record.get("data_type") != "community_reply")
    replies = sum(1 for record in records if record.get("data_type") == "community_reply")
    last_data_at = max((record.get("occurred_at") or "" for record in records), default=None)
    base = {
        "status": _marketing_status(conn, brand_id, channel, bool(records)),
        "total": len(records),
        "posts": posts,
        "replies": replies,
        "total_views": totals["views"],
        "total_likes": totals["likes"],
        "total_comments": totals["comments"],
        "total_engagement": totals["engagement"],
        "trend": build_trend(records, start, end),
        "last_data_at": last_data_at,
    }
    if channel == "media":
        reach = 0
        publications: set[str] = set()
        ave = 0
        tiers = Counter()
        for record in records:
            metrics = record.get("metrics") or {}
            domain = str(metrics.get("publication_domain") or record.get("platform") or "unknown").strip().lower()
            if domain not in publications:
                publications.add(domain)
                reach += int(_marketing_number(metrics.get("monthly_traffic") or metrics.get("estimated_reach")))
            ave += int(_marketing_number(metrics.get("ave")))
            if metrics.get("media_tier"):
                tiers[str(metrics["media_tier"])] += 1
        base.update({"mentions": len(records), "total_reach": reach, "total_ave": ave, "publication_count": len(publications), "by_tier": [{"tier": key, "total": value} for key, value in tiers.most_common()]})
    elif channel == "creators":
        handles = set()
        account_posts = Counter()
        collab_posts = 0
        sponsored_posts = 0
        for record in records:
            metrics = record.get("metrics") or {}
            handle = metrics.get("author_handle") or record.get("author")
            if handle:
                handles.add(str(handle).lower())
                account_posts[(record.get("platform"), str(handle).strip().casefold())] += 1
            collab_posts += 1 if metrics.get("is_collab") else 0
            sponsored_posts += 1 if metrics.get("is_sponsored") else 0
        base.update({"creator_count": len(handles), "collab_posts": collab_posts, "sponsored_posts": sponsored_posts,
                     "identified_accounts": len(account_posts), "identified_posts": sum(account_posts.values()),
                     "single_post_accounts": sum(n == 1 for n in account_posts.values())})
    elif channel == "social":
        base["copy_profiles"] = owned_copy_profiles(records) if len(records) < 1000 else {}
        measured = [r for r in records if (r.get("metrics") or {}).get("engagement") not in (None, "")]
        peak = max(measured, key=lambda r: _marketing_number(r["metrics"]["engagement"]), default=None)
        base.update({"measured_posts": len(measured),
                     "peak_engagement": int(_marketing_number(peak["metrics"]["engagement"])) if peak else 0,
                     "peak_example": content_examples([peak]) if peak else []})
        base.update({"content_count": len(records), "engagement_rate": round(totals["engagement"] / totals["views"], 6) if totals["views"] else None})
    elif channel == "community":
        subchannels = set()
        for record in records:
            metrics = record.get("metrics") or {}
            sub = metrics.get("subreddit") or metrics.get("scope") or record.get("platform")
            if sub:
                subchannels.add(str(sub))
        base.update({"subchannel_count": len(subchannels), "data_source_count": len({record.get("source_id") for record in records if record.get("source_id")})})
    if with_examples:
        base["examples"] = content_examples(records)
    return base


def _marketing_ads_snapshot(conn: sqlite3.Connection, brand_id: str, start: str, end: str, *, with_examples: bool = False) -> dict:
    try:
        rows = conn.execute(
            "SELECT * FROM visible_ad_entities WHERE brand_id = ? AND date(first_seen_at) <= date(?) AND date(COALESCE(stopped_at, last_seen_at)) >= date(?) ORDER BY last_seen_at DESC",
            (brand_id, end, start),
        ).fetchall()
    except sqlite3.OperationalError:
        rows = []
    ads = [dict(row) for row in rows]
    active = [row for row in ads if row.get("active_status") == "active"]
    new_ads = sum(1 for row in ads if start <= (row.get("first_seen_at") or "")[:10] <= end)
    stopped_ads = sum(1 for row in ads if start <= (row.get("stopped_at") or "")[:10] <= end)
    changed_ads = conn.execute(
        """SELECT COUNT(DISTINCT entity_id) FROM visible_ad_events
           WHERE brand_id = ? AND event_type = 'creative_changed'
           AND event_at >= ? AND event_at < date(?, '+1 day')""",
        (brand_id, start, end),
    ).fetchone()[0]
    try:
        daily_rows = conn.execute(
            "SELECT observed_date AS date, COUNT(*) AS total, SUM(CASE WHEN active_status = 'active' THEN 1 ELSE 0 END) AS active FROM visible_ad_snapshots WHERE brand_id = ? AND date(observed_date) BETWEEN date(?) AND date(?) GROUP BY observed_date ORDER BY observed_date",
            (brand_id, start, end),
        ).fetchall()
        trend = [dict(row) for row in daily_rows]
    except sqlite3.OperationalError:
        trend = []
    starts = Counter((row.get("first_seen_at") or "")[:10] for row in ads)
    stops = Counter((row.get("stopped_at") or "")[:10] for row in ads)
    for point in trend:
        point["new"] = starts[point["date"]]
        point["stopped"] = stops[point["date"]]
    result = {
        "status": _marketing_status(conn, brand_id, "ads", bool(ads)),
        "total_ads": len(ads), "active_ads": len(active), "new_ads": new_ads,
        "stopped_ads": stopped_ads, "changed_ads": changed_ads, "trend": trend,
        "last_data_at": max((row.get("last_seen_at") or "" for row in ads), default=None),
    }
    if with_examples and ads:
        # Use dated observations. The entity's current copy can postdate a historical window.
        samples = conn.execute(
            """WITH copies AS (SELECT MAX(s.observed_date) AS occurred_at, s.creative_body AS body,
                      e.platform, e.snapshot_url AS url
               FROM visible_ad_snapshots s JOIN visible_ad_entities e ON e.id = s.entity_id
               WHERE s.brand_id = ? AND s.observed_date BETWEEN ? AND ?
                     AND length(trim(s.creative_body)) > 0
               GROUP BY s.creative_body), ranked AS (
                   SELECT *, ROW_NUMBER() OVER (ORDER BY occurred_at DESC, body) AS position,
                          COUNT(*) OVER () AS size FROM copies
               ) SELECT occurred_at, body, platform, url FROM ranked
                 WHERE position IN (1, size / 2 + 1, size) ORDER BY position""",
            (brand_id, start, end),
        ).fetchall()
        result["examples"] = content_examples([dict(row) for row in samples])
    return result


def _marketing_previous_window(start: str, end: str) -> tuple[str, str]:
    start_day, end_day = date.fromisoformat(start[:10]), date.fromisoformat(end[:10])
    span = (end_day - start_day).days + 1
    previous_end = start_day - timedelta(days=1)
    return (previous_end - timedelta(days=span - 1)).isoformat(), previous_end.isoformat()


def _marketing_overview_payload(conn: sqlite3.Connection, brand_id: str, start: str, end: str, *, with_examples: bool = False) -> dict:
    previous_start, previous_end = _marketing_previous_window(start, end)
    channels = {key: _marketing_channel_snapshot(conn, brand_id, key, start, end, with_examples=with_examples) for key in ("media", "creators", "social", "community")}
    channels["ads"] = _marketing_ads_snapshot(conn, brand_id, start, end, with_examples=with_examples)
    previous_channels = {key: _marketing_channel_snapshot(conn, brand_id, key, previous_start, previous_end, with_examples=with_examples) for key in ("media", "creators", "social", "community")}
    previous_channels["ads"] = _marketing_ads_snapshot(conn, brand_id, previous_start, previous_end, with_examples=with_examples)
    content_total = sum(channels[key].get("total", 0) for key in ("media", "creators", "social", "community"))
    previous_content_total = sum(previous_channels[key].get("total", 0) for key in ("media", "creators", "social", "community"))
    total_views = sum(channels[key].get("total_views", 0) for key in ("media", "creators", "social", "community"))
    total_engagement = sum(channels[key].get("total_engagement", 0) for key in ("media", "creators", "social", "community"))
    content_ready = content_total > 0
    kpis = {
        "content_total": _marketing_delta(content_total if content_ready else None, previous_content_total if previous_content_total else None),
        "total_views": _marketing_delta(total_views if content_ready else None, sum(previous_channels[key].get("total_views", 0) for key in previous_channels if key != "ads") or None),
        "total_engagement": _marketing_delta(total_engagement if content_ready else None, sum(previous_channels[key].get("total_engagement", 0) for key in previous_channels if key != "ads") or None),
        "media_reach": _marketing_delta(channels["media"].get("total_reach") if channels["media"].get("status") == "ready" else None, previous_channels["media"].get("total_reach") if previous_channels["media"].get("status") == "ready" else None),
        "ads_total": _marketing_delta(channels["ads"].get("total_ads") if channels["ads"].get("status") == "ready" else None, previous_channels["ads"].get("total_ads") if previous_channels["ads"].get("status") == "ready" else None),
        "ads_active": _marketing_delta(channels["ads"].get("active_ads") if channels["ads"].get("status") == "ready" else None, previous_channels["ads"].get("active_ads") if previous_channels["ads"].get("status") == "ready" else None),
        "creator_count": _marketing_delta(channels["creators"].get("creator_count") if channels["creators"].get("status") == "ready" else None, previous_channels["creators"].get("creator_count") if previous_channels["creators"].get("status") == "ready" else None),
        "community_replies": _marketing_delta(channels["community"].get("replies") if channels["community"].get("status") == "ready" else None, previous_channels["community"].get("replies") if previous_channels["community"].get("status") == "ready" else None),
    }
    signals = []
    if channels["ads"].get("changed_ads") or channels["ads"].get("new_ads") or channels["ads"].get("stopped_ads"):
        signals.append({"domain": "ads", "severity": "medium", "title": "广告素材有生命周期变化", "detail": f"新增 {channels['ads'].get('new_ads', 0)} 条、停止 {channels['ads'].get('stopped_ads', 0)} 条、更新 {channels['ads'].get('changed_ads', 0)} 条。", "href": f"/brand/{brand_id}/marketing"})
    if channels["media"].get("total_reach", 0) and channels["media"].get("total", 0):
        signals.append({"domain": "media", "severity": "low", "title": "媒体声量已覆盖", "detail": f"本期收录 {channels['media']['total']} 篇报道，估算触达 {channels['media']['total_reach']:,}。", "href": f"/brand/{brand_id}/marketing"})
    for key, label in (("creators", "红人达人"), ("social", "社交媒体"), ("community", "社群")):
        previous_total = previous_channels[key].get("total", 0)
        current_total = channels[key].get("total", 0)
        if current_total and previous_total and current_total < previous_total * 0.7:
            signals.append({"domain": key, "severity": "medium", "title": f"{label}声量下降", "detail": f"本期 {current_total:,} 条，较上一周期减少 {previous_total - current_total:,} 条。", "href": f"/brand/{brand_id}/marketing"})
    severity_order = {"high": 0, "medium": 1, "low": 2}
    signals.sort(key=lambda item: severity_order.get(item["severity"], 9))
    yesterday_day = date.fromisoformat(end[:10]) - timedelta(days=1)
    yesterday = {"date": yesterday_day.isoformat(), "channels": {key: _marketing_channel_snapshot(conn, brand_id, key, yesterday_day.isoformat(), yesterday_day.isoformat()) if key != "ads" else _marketing_ads_snapshot(conn, brand_id, yesterday_day.isoformat(), yesterday_day.isoformat()) for key in channels}}
    yesterday["has_data"] = any((value.get("total", 0) or value.get("total_ads", 0)) for value in yesterday["channels"].values())
    coverage = {key: {"status": value.get("status", "empty"), "last_data_at": value.get("last_data_at")} for key, value in channels.items()}
    window = {"start": start, "end": end, "previous_start": previous_start, "previous_end": previous_end}
    earlier = {}
    if with_examples and any(m["status"] == "ready" for m in channels.values()):
        earlier_start, earlier_end = _marketing_previous_window(previous_start, previous_end)
        window.update(earlier_start=earlier_start, earlier_end=earlier_end)
        earlier = {key: _marketing_channel_snapshot(conn, brand_id, key, earlier_start, earlier_end, with_examples=True)
                   for key in channels if key != "ads"}
        earlier["ads"] = _marketing_ads_snapshot(conn, brand_id, earlier_start, earlier_end, with_examples=True)
    research = marketing_evidence(channels, previous_channels, window, earlier)
    strategy = owned_strategy(channels, previous_channels, earlier, research)
    for module in channels.values():
        module.pop("examples", None)
        module.pop("copy_profiles", None)
    yesterday["channels"]["social"].pop("copy_profiles", None)
    return {"range": window, "kpis": kpis, "modules": channels, "coverage": coverage, "yesterday": yesterday,
            "signals": signals[:12], "research": research, "candidates": rule_findings(channels, previous_channels),
            "strategy_candidates": strategy}


def _marketing_fallback_summary(payload: dict) -> dict:
    findings = grounded_findings(payload["candidates"], payload["research"]["evidence"])
    strategies = grounded_strategies(payload.get("strategy_candidates", []), payload["research"]["evidence"])
    cards = strategies or findings
    return {"mode": "fallback", "findings": findings, "strategies": strategies, "summary": cards[0]["title"] if cards else MARKETING_EMPTY,
            "range": payload["range"]}


@router.get("/marketing/overview")
def marketing_overview(brand_id: str, days: int = 30, start_date: str | None = None, end_date: str | None = None, conn: sqlite3.Connection = Depends(get_conn)):
    start, end = resolve_window(days, start_date, end_date)
    payload = _marketing_overview_payload(conn, brand_id, start, end)
    saved = ai.get_cached_summary(conn, _MARKETING_REPORT_PREFIX + "|".join((brand_id, start, end)))
    payload["summary_preview"] = saved or _marketing_fallback_summary(payload)
    del payload["research"], payload["candidates"], payload["strategy_candidates"]
    return payload


@router.get("/marketing/overview/summary")
def marketing_overview_summary(brand_id: str, days: int = 30, start_date: str | None = None, end_date: str | None = None,
                              refresh: bool = False, conn: sqlite3.Connection = Depends(get_conn),
                              background: bool = False, cached_only: bool = False):
    start, end = resolve_window(days, start_date, end_date)
    cache_key = (brand_id, start, end)
    now = time.monotonic()
    persistent_key = _MARKETING_REPORT_PREFIX + "|".join(cache_key)
    if background:
        previous = ai.get_cached_summary(conn, persistent_key)

        def generate(worker):
            result = _generate_marketing_summary(worker, brand_id, start, end, cache_key, persistent_key)
            if result.get("summary_notice") and previous and previous.get("mode") == "ai":
                return {**previous, "cached": True, "summary_notice": "本次更新未完成，当前显示上次成功的营销总结。"}
            return result

        job = analysis_job(conn, persistent_key, generate, start=not cached_only and (refresh or previous is None),
                           refresh=refresh or previous is None)
        snapshot = {**previous, "cached": True} if previous is not None else {}
        return {**snapshot, **job}
    if not refresh:
        persistent = ai.get_cached_summary(conn, persistent_key)
        if persistent is not None:
            _MARKETING_OVERVIEW_CACHE[cache_key] = (now, persistent)
            return {**persistent, "cached": True}
    cached = _MARKETING_OVERVIEW_CACHE.get(cache_key)
    if not refresh and cached and now - cached[0] < _MARKETING_SUMMARY_TTL_SECONDS:
        return {**cached[1], "cached": True}
    if cached_only:
        return {}
    return _generate_marketing_summary(conn, brand_id, start, end, cache_key, persistent_key)


def _generate_marketing_summary(conn, brand_id, start, end, cache_key, persistent_key):
    with ai.measure_preparation("marketing-overview"):
        payload = _marketing_overview_payload(conn, brand_id, start, end, with_examples=True)
    transient_failure = False
    if not any(ref.startswith("current.") for ref in payload["research"]["evidence"]) or not ai.is_configured(conn):
        result = _marketing_fallback_summary(payload)
    else:
        try:
            result = {"mode": "ai", **ai.summarize_marketing_overview(conn, payload["research"])}
            if not result.get("findings") and not result.get("strategies"):
                result = _marketing_fallback_summary(payload)
            elif not result.get("strategies"):
                result["strategies"] = grounded_strategies(payload.get("strategy_candidates", []), payload["research"]["evidence"])
            elif not result.get("findings"):
                result["findings"] = grounded_findings(payload["candidates"], payload["research"]["evidence"])
        except ai.LlmError:
            transient_failure = True
            result = _marketing_fallback_summary(payload)
            result["summary_notice"] = "AI 研判暂未完成，可点击「重新研判」重试。"
    result.update({"range": payload["range"], "cached": False})
    if not transient_failure:
        _MARKETING_OVERVIEW_CACHE[cache_key] = (time.monotonic(), result)
        ai.put_cached_summary(conn, persistent_key, result)
    return result
