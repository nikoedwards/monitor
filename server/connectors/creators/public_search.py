"""Logged-out Bing discovery for Instagram and TikTok creators.

Search engines and explicitly imported candidates are used only to discover
public profile URLs. Actual post normalization is delegated to the existing
Instagram/TikTok public adapters, which do not use credentials or bypass
private/login-gated content.
"""
from __future__ import annotations

import base64
import json
import re
import sqlite3
from datetime import datetime
from urllib.parse import parse_qs, quote_plus, unquote, urlparse

from ...fetchers import FetchError, fetch_page
from ...util import clean_text
from ..public_social import collect_instagram_public, collect_tiktok_public
from ..base import CollectionBatch
from .base import CreatorPost, CreatorProvider, collection_since, recent_creator_posts

_BING = "https://www.bing.com/search"
_MAX_QUERIES = 6
_MAX_CANDIDATES = 8


def _unwrap_bing_url(value: str) -> str:
    value = clean_text(value)
    if not value:
        return ""
    parsed = urlparse(value)
    if parsed.path == "/ck/a" or parsed.query:
        target = parse_qs(parsed.query).get("u", [""])[0]
        if target.startswith(("http://", "https://")):
            value = unquote(target)
        elif target.startswith("a1"):
            try:
                encoded = target[2:] + "=" * (-len(target[2:]) % 4)
                decoded = base64.urlsafe_b64decode(encoded).decode("utf-8")
                if decoded.startswith(("http://", "https://")):
                    value = decoded
            except (ValueError, UnicodeDecodeError):
                pass
    return value


def _profile_url(platform: str, value: str) -> tuple[str, str]:
    """Convert a result URL into a public profile URL and stable handle."""
    url = _unwrap_bing_url(value)
    parsed = urlparse(url)
    host = (parsed.hostname or "").lower().removeprefix("www.")
    if platform == "instagram" and not (host == "instagram.com" or host.endswith(".instagram.com")):
        return "", ""
    if platform == "tiktok" and not (host == "tiktok.com" or host.endswith(".tiktok.com")):
        return "", ""
    parts = [part for part in parsed.path.split("/") if part]
    if platform == "instagram":
        if not parts or parts[0].lower() in {"p", "reel", "reels", "tv", "explore", "accounts"}:
            return "", ""
        handle = parts[0].lstrip("@").strip().lower()
        if not re.fullmatch(r"[a-z0-9._-]{2,64}", handle):
            return "", ""
        return f"https://www.instagram.com/{handle}/", handle
    # TikTok profile pages begin with @handle; video/search/tag pages are not
    # stable profile targets for the public profile adapter.
    if not parts or not parts[0].startswith("@"):
        return "", ""
    handle = parts[0].lstrip("@").strip().lower()
    if not re.fullmatch(r"[a-z0-9._-]{2,64}", handle):
        return "", ""
    return f"https://www.tiktok.com/@{handle}", handle


def _bing_freshness(cadence: str) -> str:
    # Bing's shortest supported window is a day. The provider applies the
    # precise hourly/daily/weekly cutoff to each platform post afterwards.
    return "Week" if (cadence or "daily").lower() == "weekly" else "Day"


def discover_profile_urls(
    platform: str,
    query: str,
    *,
    cadence: str = "daily",
    since: datetime | None = None,
    limit: int = _MAX_CANDIDATES,
) -> list[tuple[str, str]]:
    """Return distinct public account URLs from one Bing result page."""
    freshness = _bing_freshness(cadence)
    # Account pages are evergreen. Applying a publication date operator to the
    # profile discovery query makes search engines hide stable profiles before
    # post collection can apply the precise time window.
    search = f"site:{platform}.com {query}"
    url = f"{_BING}?q={quote_plus(search)}&freshness={freshness}"
    page = fetch_page(url, timeout=18)
    found: list[tuple[str, str]] = []
    seen: set[str] = set()
    for anchor in page.get("anchors", []) or []:
        profile, handle = _profile_url(platform, str(anchor))
        if profile and profile not in seen:
            seen.add(profile)
            found.append((profile, handle))
            if len(found) >= max(1, limit):
                break
    return found


class PublicSearchCreatorProvider(CreatorProvider):
    """Free public-web keyword discovery for Instagram or TikTok."""

    name = "bing_public_search"

    def __init__(self, platform: str, max_results: int = 12) -> None:
        if platform not in {"instagram", "tiktok"}:
            raise ValueError(f"Unsupported public search platform: {platform}")
        self.platform = platform
        self.max_results = max(1, min(max_results, 24))

    def collect(self, conn: sqlite3.Connection, brand: dict, queries: list[str]) -> list[CreatorPost]:
        posts: dict[str, CreatorPost] = {}
        candidates: list[tuple[str, str, str]] = []
        seen_profiles: set[str] = set()
        official_handles: set[str] = set()
        discovery_failures: list[str] = []
        discovery_succeeded = 0
        cadence = str(brand.get("_collection_cadence") or "daily")
        since = collection_since(brand)
        social_links = brand.get("social_links") or brand.get("social_links_json") or {}
        if isinstance(social_links, str):
            try:
                social_links = json.loads(social_links or "{}")
            except (TypeError, ValueError):
                social_links = {}
        configured = social_links.get(self.platform) if isinstance(social_links, dict) else None
        if configured:
            profile, handle = _profile_url(self.platform, str(configured))
            if profile and handle:
                candidates.append((profile, handle, "configured_account"))
                seen_profiles.add(profile)
                official_handles.add(handle)
        if brand.get("id"):
            rows = conn.execute(
                "SELECT url, channel FROM links WHERE brand_id = ? AND platform = ? "
                "AND dimension = 'marketing' AND channel IN ('social', 'creators') "
                "AND status = 'active' ORDER BY created_at, id",
                (brand["id"], self.platform),
            )
            for url, channel in rows:
                profile, handle = _profile_url(self.platform, url or "")
                if profile and channel == "social":
                    official_handles.add(handle)
                if profile and profile not in seen_profiles:
                    candidates.append((profile, handle, "configured_account"))
                    seen_profiles.add(profile)
                if len(candidates) >= _MAX_CANDIDATES:
                    break
        # Manual candidates are an explicit, durable discovery source. This is
        # useful when a search engine does not index a public Instagram/TikTok
        # profile even though its page is directly readable.
        try:
            candidate_rows = conn.execute(
                "SELECT url, handle FROM creator_candidates "
                "WHERE brand_id = ? AND platform = ? AND review_status != 'rejected' "
                "ORDER BY updated_at DESC LIMIT ?",
                (brand.get("id") or "", self.platform, _MAX_CANDIDATES),
            ).fetchall()
        except sqlite3.OperationalError:
            candidate_rows = []
        for row in candidate_rows:
            if len(candidates) >= _MAX_CANDIDATES:
                break
            candidate_url = row[0] or ""
            candidate_handle = row[1] or ""
            profile, handle = _profile_url(self.platform, str(candidate_url))
            if not profile and candidate_handle:
                handle = str(candidate_handle).lstrip("@").strip().lower()
                if re.fullmatch(r"[a-z0-9._-]{2,64}", handle):
                    profile = (
                        f"https://www.instagram.com/{handle}/"
                        if self.platform == "instagram"
                        else f"https://www.tiktok.com/@{handle}"
                    )
            if profile and handle and profile not in seen_profiles:
                candidates.append((profile, handle, "manual_candidate"))
                seen_profiles.add(profile)
                if len(candidates) >= _MAX_CANDIDATES:
                    break
        # Verified keyword permalinks already provide discovery. Still collect
        # all configured and manually imported profiles above.
        profile_queries = [] if brand.get("_verified_creator_index") else queries[:_MAX_QUERIES]
        for query in [str(q).strip() for q in profile_queries if str(q).strip()]:
            if len(candidates) >= _MAX_CANDIDATES:
                break
            try:
                discovered = discover_profile_urls(self.platform, query, cadence=cadence, since=since)
                discovery_succeeded += 1
            except (FetchError, OSError, ValueError) as exc:
                discovery_failures.append(str(exc)[:160])
                continue
            for profile, handle in discovered:
                if profile in seen_profiles:
                    continue
                seen_profiles.add(profile)
                candidates.append((profile, handle, query))
                if len(candidates) >= _MAX_CANDIDATES:
                    break
            if len(candidates) >= _MAX_CANDIDATES:
                break

        if not candidates and discovery_succeeded == 0 and discovery_failures:
            raise FetchError(
                f"Bing {self.platform} 关键词发现失败：{discovery_failures[0]}"
            )
        if not candidates:
            if brand.get("_verified_creator_index"):
                return []
            return CollectionBatch(status="partial", error="未找到可读取的公开主页。请添加品牌监控主页，或在设置中配置 Ensemble Data Token。")

        profile_failures: list[str] = []
        profiles_succeeded = 0
        for profile, handle, query in candidates:
            try:
                if self.platform == "instagram":
                    profile_posts = collect_instagram_public(profile, handle, limit=self.max_results)
                else:
                    profile_posts = collect_tiktok_public(profile, handle, limit=self.max_results)
                if getattr(profile_posts, "error", ""):
                    profile_failures.append(profile_posts.error)
                profiles_succeeded += 1
            except (FetchError, OSError, ValueError) as exc:
                profile_failures.append(str(exc)[:160])
                continue
            for post in recent_creator_posts(profile_posts or [], brand):
                post.raw.setdefault("collection_method", "bing_public_search")
                post.raw["discovery_query"] = query
                if post.author_handle.casefold() == handle and handle in official_handles:
                    post.raw["official_account_brand"] = brand.get("name") or ""
                posts.setdefault(f"{post.platform}:{post.external_id}", post)
        if candidates and profiles_succeeded == 0 and profile_failures:
            raise FetchError(
                f"{self.platform} 公开主页采集失败：{profile_failures[0]}"
            )
        failures = profile_failures + discovery_failures
        if failures:
            return CollectionBatch(posts.values(), status="partial", error=f"部分主页或搜索未能读取：{failures[0]}")
        return list(posts.values())
