"""Discover publicly indexed creator permalinks and verify the original posts."""
from __future__ import annotations

import json
import re
from datetime import datetime, timezone
from email.utils import parsedate_to_datetime
from urllib.parse import urlencode, urlsplit
from xml.etree import ElementTree as ET

from ...fetchers import FetchError, fetch_bytes, fetch_json, fetch_text
from ...util import html_fragment_to_text
from ..base import CollectionBatch
from ..public_social import _json_script, instagram_posts_from_feed, tiktok_posts_from_data
from ..social_discovery import INDEX_LIMIT, _index_destinations
from .base import CreatorPost, CreatorProvider, collection_since, recent_creator_posts


def _x_public_post(target):
    """Verify the indexed status against X's public embed before using its text."""
    pattern = r"https://(?:www\.)?(?:x|twitter)\.com/([A-Za-z0-9_]{1,15})/status/([0-9]{15,20})/?"
    match = re.fullmatch(pattern, target.split("?", 1)[0], re.I)
    if not match:
        raise FetchError("索引结果未提供有效的 X 原帖链接。")
    handle, post_id = match.groups()
    url = f"https://x.com/{handle}/status/{post_id}"
    embed = fetch_json("https://publish.twitter.com/oembed?" + urlencode({
        "url": url, "omit_script": "true", "hide_thread": "true",
    }), timeout=12)
    canonical = re.fullmatch(pattern, str(embed.get("url", "")), re.I) if isinstance(embed, dict) else None
    if not canonical or canonical[1].lower() != handle.lower() or canonical[2] != post_id:
        raise FetchError("X 公开嵌入未确认原帖作者和帖子 ID。")
    caption = re.search(r"<p\b[^>]*>(.*?)</p>", str(embed.get("html") or ""), re.I | re.S)
    body = html_fragment_to_text(caption[1]) if caption else ""
    if not body:
        raise FetchError("X 公开嵌入未返回原帖正文。")
    published = datetime.fromtimestamp(((int(post_id) >> 22) + 1288834974657) / 1000, timezone.utc)
    return CreatorPost(platform="x", external_id=post_id, url=url, title=body[:200], body=body,
                       author=embed.get("author_name") or handle, author_handle=handle.lower(),
                       author_url=f"https://x.com/{handle}", occurred_at=published.isoformat(),
                       raw={"collection_method": "x_public_oembed", "date_source": "x_post_id"})


def _instagram_media(html, code):
    for script in re.finditer(r'<script[^>]*type=["\']application/json["\'][^>]*>(.*?)</script>', html, re.I | re.S):
        try:
            nodes = [json.loads(script[1])]
        except ValueError:
            continue
        while nodes:
            node = nodes.pop()
            if isinstance(node, dict):
                user = node.get("user")
                if node.get("code") == code and node.get("taken_at") and isinstance(user, dict) and user.get("username"):
                    return node
                nodes.extend(node.values())
            elif isinstance(node, list):
                nodes.extend(node)
    raise FetchError("Instagram 原帖未返回作者和发布时间。")


def _read_post(platform, target):
    if platform == "x":
        return _x_public_post(target)
    parsed = urlsplit(target)
    hosts = {platform + ".com", "www." + platform + ".com"}
    if parsed.scheme != "https" or parsed.netloc.lower() not in hosts:
        raise FetchError("公开索引未解析到平台原帖。")
    if platform == "instagram":
        match = re.fullmatch(r"/(?:[\w.]+/)?(p|reel|tv)/([A-Za-z0-9_-]+)/?", parsed.path)
        if not match:
            raise FetchError("Instagram 搜索结果未提供公开帖子链接。")
        url = f"https://www.instagram.com/{match[1]}/{match[2]}/"
        media = _instagram_media(fetch_text(url), match[2])
        handle = media["user"]["username"]
        posts = instagram_posts_from_feed({"items": [media]}, f"https://www.instagram.com/{handle}/")
    else:
        match = re.fullmatch(r"/@([\w.-]+)/video/([0-9]+)/?", parsed.path)
        if not match:
            raise FetchError("TikTok 搜索结果未提供公开视频链接。")
        account = f"https://www.tiktok.com/@{match[1]}"
        url = f"{account}/video/{match[2]}"
        state = _json_script(fetch_text(url), "__UNIVERSAL_DATA_FOR_REHYDRATION__")
        detail = state.get("__DEFAULT_SCOPE__", {}).get("webapp.video-detail", {})
        item = (detail.get("itemInfo") or {}).get("itemStruct") or {}
        user = item.get("author") or {}
        if (str(item.get("id")) != match[2] or item.get("privateItem") or not isinstance(user, dict)
                or str(user.get("uniqueId", "")).casefold() != match[1].casefold()):
            raise FetchError("TikTok 原帖未能核对视频和作者。")
        stats = item.get("statsV2") or item.get("stats") or {}
        entry = {"id": match[2], "webpage_url": url, "description": item.get("desc"),
                 "timestamp": item.get("createTime"), "view_count": stats.get("playCount"),
                 "like_count": stats.get("diggCount"), "comment_count": stats.get("commentCount"),
                 "repost_count": stats.get("shareCount"), "save_count": stats.get("collectCount")}
        posts = tiktok_posts_from_data({"user": user}, [entry], account)
        if posts:
            posts[0].thumbnail_url = (item.get("video") or {}).get("cover") or ""
    if not posts or not posts[0].occurred_at:
        raise FetchError("无法核对原帖发布时间。")
    posts[0].url = url
    posts[0].raw["collection_method"] = "public_index_permalink"
    return posts[0]


def _compact(value):
    return re.sub(r"\s+", "", value).casefold().lstrip("#")


def _index_links(platform, terms, brand):
    now = datetime.now(timezone.utc)
    days = max(1, min(30, round((now - collection_since(brand, now=now)).total_seconds() / 86400)))
    expression = " OR ".join('"' + term.replace('"', ' ') + '"' for term in terms)
    query = f"site:{platform}.com ({expression}) when:{days}d"
    url = "https://news.google.com/rss/search?" + urlencode({"q": query, "hl": "en-US", "gl": "US", "ceid": "US:en"})
    channel = ET.fromstring(fetch_bytes(url, accept="application/rss+xml", timeout=15)).find("channel")
    if channel is None:
        raise FetchError("公开搜索索引未返回结果列表。")
    candidates = {}
    hosts = {platform + ".com", "www." + platform + ".com"}
    if platform == "x":
        hosts.update({"twitter.com", "www.twitter.com"})
    for row in channel.findall("item"):
        source = row.find("source")
        if source is None or urlsplit(source.get("url", "")).hostname not in hosts:
            continue
        link = row.findtext("link") or ""
        if not re.fullmatch(r"https://news\.google\.com/rss/articles/[A-Za-z0-9_-]+(?:\?[^#\s]*)?", link):
            continue
        if not any(_compact(term) in _compact(row.findtext("title") or "") for term in terms):
            continue
        try:
            candidates[link] = parsedate_to_datetime(row.findtext("pubDate") or "").timestamp()
        except (ValueError, TypeError, OverflowError):
            candidates[link] = 0
    return sorted(candidates, key=candidates.get, reverse=True)


def indexed_posts(platform, brand, queries):
    terms = {}
    for query in queries:
        if _compact(query):
            terms.setdefault(_compact(query), query.lstrip("#"))
    links = _index_links(platform, terms.values(), brand) if terms else []
    if not links:
        if platform == "x":
            return CollectionBatch(status="index_empty", error="当前窗口的公开索引未收录匹配的 X 帖子。")
        return CollectionBatch()
    targets = _index_destinations(links[:INDEX_LIMIT], report_rate_limit=True)
    posts = {}
    failures = []
    for link in links[:INDEX_LIMIT]:
        try:
            post = _read_post(platform, targets.get(link, ""))
        except (FetchError, ValueError, OSError) as exc:
            failures.append(str(exc))
            continue
        matches = [term for key, term in terms.items() if key in _compact(post.body)]
        if matches and recent_creator_posts([post], brand):
            post.raw.update(index_url=link, matched_queries=matches)
            name = str(brand.get("name") or "").strip()
            if platform == "x" and name and re.search(
                rf"\b(?:supported by|sponsored by|(?:paid |in )?partnerships? with)\s*[:：]?\s*@?{re.escape(name)}(?!\w)",
                post.body, re.I,
            ):
                post.raw["disclosed_brand_partner"] = name
            posts[post.external_id] = post
    if failures:
        status = "rate_limited" if any("429" in msg for msg in failures) else "partial"
        return CollectionBatch(posts.values(), status=status, error=f"{len(failures)} 条候选原帖无法核对。{failures[0]}")
    if len(links) > INDEX_LIMIT:
        return CollectionBatch(posts.values(), status="index_limited",
                               error=f"共发现 {len(links)} 条索引候选，本次核验最近 {INDEX_LIMIT} 条。")
    return CollectionBatch(posts.values())


class IndexedCreatorProvider(CreatorProvider):
    name = "indexed_creator_search"

    def __init__(self, platform, profiles=None):
        self.platform = platform
        self.profiles = profiles

    def collect(self, conn, brand, queries):
        try:
            indexed = indexed_posts(self.platform, brand, queries)
        except (FetchError, OSError, ValueError, ET.ParseError) as exc:
            status = "rate_limited" if "429" in str(exc) else "error"
            indexed = CollectionBatch(status=status, error=f"公开原帖搜索失败。{exc}")
        if self.profiles is None:
            return indexed
        try:
            profiles = self.profiles.collect(conn, {**brand, "_verified_creator_index": bool(indexed)}, queries)
        except (FetchError, OSError, ValueError) as exc:
            profiles = CollectionBatch(status="error", error=str(exc))
        posts = {post.external_id: post for post in profiles}
        for post in indexed:
            prior = posts.get(post.external_id)
            if prior and prior.raw.get("official_account_brand"):
                post.raw["official_account_brand"] = prior.raw["official_account_brand"]
            posts[post.external_id] = post
        status = indexed.status
        notes = [indexed.error]
        if profiles and not indexed and status != "rate_limited":
            status = "profile_only"
            notes.insert(0, "本次仅取得账号主页内容。")
        if getattr(profiles, "error", ""):
            notes.append(profiles.error)
            if getattr(profiles, "status", "") == "rate_limited":
                status = "rate_limited"
            elif status == "ok" and getattr(profiles, "status", "ok") != "ok":
                status = "partial"
        return CollectionBatch(posts.values(), status=status, error=" ".join(filter(None, notes)))
