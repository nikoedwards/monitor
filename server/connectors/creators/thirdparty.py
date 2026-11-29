"""Ensemble Data search for TikTok videos and Instagram public account posts."""
from __future__ import annotations

import sqlite3
from datetime import datetime, timedelta, timezone
from urllib.parse import quote_plus, urlencode

from ...fetchers import FetchError, fetch_json
from ...util import clean_text
from ..base import CollectionBatch
from ..public_social import instagram_posts_from_user
from .base import CreatorPost, CreatorProvider, collection_since, recent_creator_posts

_BASE = "https://ensembledata.com/apis"


def _to_int(value) -> int | None:
    try:
        return int(value)
    except (TypeError, ValueError):
        return None


def _first(d: dict, *keys):
    for key in keys:
        if isinstance(d, dict) and d.get(key) not in (None, ""):
            return d[key]
    return None


def _url(value) -> str:
    """Return a usable image URL from the provider's loose image shapes."""
    if isinstance(value, str):
        return value.strip()
    if isinstance(value, dict):
        for key in ("url", "src", "href"):
            candidate = value.get(key)
            if isinstance(candidate, str) and candidate.strip():
                return candidate.strip()
    return ""


def _occurred(value) -> str:
    if value in (None, ""):
        return ""
    if isinstance(value, (int, float)):
        try:
            return datetime.fromtimestamp(float(value), timezone.utc).replace(microsecond=0).isoformat()
        except (TypeError, ValueError, OSError, OverflowError):
            return ""
    text = str(value).strip()
    if text.isdigit():
        try:
            return datetime.fromtimestamp(float(text), timezone.utc).replace(microsecond=0).isoformat()
        except (TypeError, ValueError, OSError, OverflowError):
            return ""
    return text


def _rows(data: dict, key: str) -> list:
    value = data.get(key)
    if not isinstance(value, list):
        raise FetchError(f"聚合器响应缺少 {key} 列表。")
    return value


def _thumbnail(item: dict, _depth: int = 0) -> str:
    """Extract post media from Instagram/TikTok/X response variants.

    Aggregator responses are not consistent across platforms or API versions:
    some return a flat ``display_url``/``thumbnail_url``, while Instagram may
    nest candidates under ``image_versions2`` or ``carousel_media``.  Keep the
    extraction defensive so a schema change only removes a preview instead of
    dropping the whole post.
    """
    direct = _first(
        item,
        "thumbnail_url", "thumbnailUrl", "thumbnail_src", "thumbnailSrc",
        "cover_url", "coverUrl", "display_url", "displayUrl", "display_uri",
        "displayUri", "image_url", "imageUrl", "photo_url", "photoUrl",
        "media_url", "mediaUrl", "thumbnail", "image", "cover", "poster",
    )
    found = _url(direct)
    if found:
        return found

    for container in (
        item.get("image_versions2"),
        item.get("images"),
        item.get("thumbnails"),
        item.get("thumbnail_resources"),
        item.get("thumbnailResources"),
        item.get("display_resources"),
        item.get("displayResources"),
        item.get("video_versions"),
    ):
        if isinstance(container, dict):
            candidates = container.get("candidates") or container.get("items") or []
            if isinstance(candidates, list):
                for candidate in candidates:
                    found = _url(candidate)
                    if found:
                        return found
            found = _url(container)
            if found:
                return found
        elif isinstance(container, list):
            for candidate in container:
                found = _url(candidate)
                if found:
                    return found

    carousel = item.get("carousel_media") or item.get("carouselMedia") or []
    if isinstance(carousel, list):
        for media in carousel:
            if not isinstance(media, dict):
                continue
            found = _thumbnail(media, _depth + 1)
            if found:
                return found

    # Some aggregator versions wrap the actual post under ``media``, ``node``,
    # ``post`` or ``data``. Keep this bounded so malformed payloads cannot
    # recurse forever while still covering the common Instagram shapes.
    if _depth < 3:
        for key in ("media", "post", "node", "item", "data", "result"):
            nested = item.get(key)
            if isinstance(nested, dict):
                found = _thumbnail(nested, _depth + 1)
                if found:
                    return found
            elif isinstance(nested, list):
                for child in nested:
                    if isinstance(child, dict):
                        found = _thumbnail(child, _depth + 1)
                        if found:
                            return found
    return ""


class ThirdPartyCreatorProvider(CreatorProvider):
    """Aggregator-backed provider for platforms without a free official API."""

    name = "ensembledata"

    def __init__(self, platform: str, token: str, max_results: int = 25) -> None:
        self.platform = platform
        self.token = token
        self.max_results = max(1, min(max_results, 50))

    def collect(self, conn: sqlite3.Connection, brand: dict, queries: list[str]) -> list[CreatorPost]:
        posts: dict[str, CreatorPost] = {}
        failures: list[str] = []
        seen_users: set[str] = set()
        if self.platform == "instagram":
            # The Instagram search API discovers accounts, places and tags.
            # Searching a second time for the compact tag rarely adds an account.
            queries = list(dict.fromkeys(q.lstrip("#") for q in queries))
        lookback = datetime.now(timezone.utc) - collection_since(brand)
        # Schedulers round the cutoff to seconds. Don't expand a normal daily
        # or weekly search because a few seconds passed before the request.
        period = next((days for days in (1, 7, 30) if lookback <= timedelta(days=days, seconds=5)), 90)
        for query in queries:
            try:
                if self.platform == "instagram":
                    found = self._instagram_posts(query, seen_users)
                else:
                    found = self._tiktok_posts(query, period)
            except (FetchError, ValueError) as exc:
                if "HTTP Error 429" in str(exc):
                    return CollectionBatch(posts.values(), status="rate_limited", error="关键词聚合器已达到请求频率限制。")
                failures.append(str(exc).replace(quote_plus(self.token), "***").replace(self.token, "***")[:240])
                continue
            for post in recent_creator_posts(found, brand):
                existing = posts.setdefault(post.external_id, post)
                matched = existing.raw.setdefault("matched_queries", [])
                if query not in matched:
                    matched.append(query)
            if getattr(found, "error", ""):
                failures.append(found.error)
        if failures and not posts and len(failures) == len(queries):
            raise FetchError(f"{self.platform} 聚合器关键词搜索失败：{failures[0]}")
        if failures:
            return CollectionBatch(posts.values(), status="partial", error=failures[0])
        return list(posts.values())

    def _request(self, path: str, **params) -> dict:
        query = urlencode({**params, "token": self.token})
        result = fetch_json(f"{_BASE}{path}?{query}", timeout=20)
        if not isinstance(result, dict) or not isinstance(result.get("data"), dict):
            raise FetchError("聚合器未返回有效数据，请检查 Token、额度及接口状态。")
        return result["data"]

    def _tiktok_posts(self, query: str, period: int) -> list[CreatorPost]:
        data = self._request("/tt/keyword/search", name=query, period=period)
        posts = []
        invalid = 0
        for row in _rows(data, "data")[:self.max_results]:
            if isinstance(row, dict) and row.get("type", 1) != 1 and not row.get("aweme_info"):
                continue  # A user or topic suggestion.
            item = row.get("aweme_info", row) if isinstance(row, dict) else None
            post = self._normalize(item, query)
            if post and post.occurred_at:
                posts.append(post)
            else:
                invalid += 1
        if invalid:
            return CollectionBatch(posts, status="partial", error=f"{invalid} 条 TikTok 视频缺少内容 ID 或发布时间。")
        return posts

    def _instagram_posts(self, query: str, seen_users: set[str]) -> list[CreatorPost]:
        data = self._request("/instagram/search", text=query)
        for row in _rows(data, "users"):
            user = row.get("user") if isinstance(row, dict) else None
            if not isinstance(user, dict) or not user.get("pk") or not user.get("username"):
                raise FetchError("Instagram 搜索结果缺少账号信息。")
            uid = str(user["pk"])
            if user.get("is_private") or uid in seen_users:
                continue
            # Read one page from the highest ranked public account per query.
            feed = self._request("/instagram/user/posts", user_id=uid, depth=1, chunk_size=min(self.max_results, 10))
            edges = _rows(feed, "posts")
            profile = {**user, "edge_owner_to_timeline_media": {"edges": edges}}
            posts = instagram_posts_from_user(profile, f"https://www.instagram.com/{user['username']}/", limit=self.max_results)
            if edges and not posts:
                raise FetchError("Instagram 返回了帖子，但无法解析。")
            seen_users.add(uid)
            for post in posts:
                post.raw.update(provider=self.name, collection_method="instagram_account_search", query=query)
            return posts
        return []

    def _normalize(self, item: dict, query: str) -> CreatorPost | None:
        if not isinstance(item, dict):
            return None
        if self.platform == "tiktok":
            creator = item.get("author") or {}
            stats = item.get("statistics") or {}
            cover = ((item.get("video") or {}).get("cover") or {}).get("url_list") or []
            item = {**stats, **item, "username": creator.get("unique_id") or item.get("username"),
                    "nickname": creator.get("nickname") or item.get("nickname"),
                    "thumbnail_url": cover[0] if cover else item.get("thumbnail_url")}
        external_id = str(_first(item, "id", "aweme_id", "pk", "tweet_id", "shortcode") or "").strip()
        if not external_id:
            return None
        author = clean_text(str(_first(item, "username", "nickname", "author_name", "screen_name") or ""))
        thumbnail_url = _thumbnail(item)
        avatar_url = _url(_first(item, "avatar_url", "avatarUrl", "profile_pic_url", "profilePicUrl", "author_avatar"))
        url = str(_first(item, "url", "permalink", "share_url") or "").strip()
        if not url:
            if self.platform == "instagram":
                url = f"https://www.instagram.com/p/{external_id}/"
            elif self.platform == "tiktok":
                handle = clean_text(str(_first(item, "username", "unique_id") or "")).lstrip("@")
                url = f"https://www.tiktok.com/@{handle}/video/{external_id}" if handle else ""
            elif self.platform == "x":
                url = f"https://x.com/i/web/status/{external_id}"
        return CreatorPost(
            platform=self.platform,
            external_id=external_id,
            url=url,
            title=clean_text(str(_first(item, "title", "caption", "desc", "text") or ""))[:200],
            body=clean_text(str(_first(item, "caption", "desc", "text", "title") or "")),
            author=author,
            author_handle=clean_text(str(_first(item, "username", "screen_name", "unique_id") or "")).lower(),
            avatar_url=avatar_url,
            thumbnail_url=thumbnail_url,
            occurred_at=_occurred(_first(item, "created_at", "create_time", "taken_at")),
            views=_to_int(_first(item, "play_count", "view_count", "views")),
            likes=_to_int(_first(item, "like_count", "digg_count", "likes", "favorite_count")),
            comments=_to_int(_first(item, "comment_count", "comments", "reply_count")),
            shares=_to_int(_first(item, "share_count", "reshare_count", "retweet_count")),
            follower_count=_to_int(_first(item, "follower_count", "followers")),
            # Keep the normalized provider payload so a later API shape change
            # can still recover a cover URL at read time without losing data.
            raw={
                "query": query,
                "matched_queries": [query],
                "search_query_evidence": True,
                "provider": self.name,
                **item,
            },
        )
