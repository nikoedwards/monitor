"""Best-effort public account collectors for Instagram and TikTok.

These adapters only read data exposed to logged-out visitors.  They do not use
account credentials, solve CAPTCHAs, or attempt to access private content.
Platform web contracts change frequently, so normalization is deliberately
defensive and failures are surfaced on the configured account link.
"""
from __future__ import annotations

import json
import re
from datetime import datetime, timezone
from html import unescape
from html.parser import HTMLParser
from typing import Any

from ..fetchers import FetchError, fetch_text
from ..browser_jobs import chromium_args, restrict_resources, run_browser_job
from .base import CollectionBatch
from .creators.base import CreatorPost

_BROWSER_USER_AGENT = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
    "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/124.0.0.0 Safari/537.36"
)
_INSTAGRAM_APP_ID = "936619743392459"
_MAX_POSTS = 12
_INSTAGRAM_SHORTCODE_ALPHABET = "ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789-_"


def _number(value: Any) -> int | None:
    try:
        return int(value)
    except (TypeError, ValueError):
        return None


def _count(value: Any) -> int | None:
    if isinstance(value, dict):
        return _number(value.get("count"))
    return _number(value)


def _timestamp(value: Any) -> str | None:
    seconds = _number(value)
    if seconds is None:
        return None
    try:
        return datetime.fromtimestamp(seconds, timezone.utc).replace(microsecond=0).isoformat()
    except (OSError, OverflowError, ValueError):
        return None


def _first_thumbnail(item: dict) -> str:
    direct = str(item.get("thumbnail") or "").strip()
    if direct:
        return direct
    for thumbnail in item.get("thumbnails") or []:
        if isinstance(thumbnail, dict) and thumbnail.get("url"):
            return str(thumbnail["url"])
    return ""


def _instagram_caption(node: dict) -> str:
    edges = ((node.get("edge_media_to_caption") or {}).get("edges") or [])
    for edge in edges:
        text = (((edge or {}).get("node") or {}).get("text") or "")
        if str(text).strip():
            return str(text).strip()
    return str(node.get("accessibility_caption") or "").strip()


def _instagram_feed_caption(item: dict) -> str:
    caption = item.get("caption")
    if isinstance(caption, dict):
        return str(caption.get("text") or "").strip()
    return str(caption or "").strip()


def _instagram_feed_thumbnail(item: dict) -> str:
    versions = item.get("image_versions2")
    candidates = versions.get("candidates") if isinstance(versions, dict) else []
    for candidate in candidates or []:
        if isinstance(candidate, dict) and candidate.get("url"):
            return str(candidate["url"])
    return str(item.get("display_uri") or "").strip()


def _instagram_followers_from_og(description: str) -> int | None:
    match = re.search(r"([\d,.]+)\s*([KMB]?)\s+Followers\b", description or "", flags=re.I)
    if not match:
        return None
    try:
        value = float(match.group(1).replace(",", ""))
    except ValueError:
        return None
    multiplier = {"": 1, "K": 1_000, "M": 1_000_000, "B": 1_000_000_000}
    return int(value * multiplier[match.group(2).upper()])


def instagram_posts_from_user(user: dict, account_url: str, *, limit: int = _MAX_POSTS) -> list[CreatorPost]:
    """Normalize Instagram's logged-out web profile response."""
    if not isinstance(user, dict) or not user.get("username"):
        raise FetchError("Instagram 公开主页未返回账号数据。")
    if user.get("is_private"):
        raise FetchError("Instagram 账号为私密账号；自采仅支持公开账号。")

    username = str(user.get("username") or "").strip().lower()
    display_name = str(user.get("full_name") or username).strip()
    follower_count = _count(user.get("edge_followed_by"))
    profile_pic = str(user.get("profile_pic_url") or "")
    timeline = user.get("edge_owner_to_timeline_media") or {}
    edges = timeline.get("edges") if isinstance(timeline, dict) else []
    posts: list[CreatorPost] = []

    for edge in (edges or [])[: max(1, limit)]:
        node = (edge or {}).get("node") if isinstance(edge, dict) else None
        if not isinstance(node, dict):
            continue
        shortcode = str(node.get("shortcode") or "").strip()
        external_id = str(node.get("id") or shortcode).strip()
        if not shortcode or not external_id:
            continue
        caption = _instagram_caption(node)
        is_video = bool(node.get("is_video"))
        product_type = str(node.get("product_type") or "")
        path = "reel" if product_type == "clips" else "p"
        thumbnail = str(node.get("thumbnail_src") or node.get("display_url") or "")
        likes = _count(node.get("edge_liked_by"))
        if likes is None:
            likes = _count(node.get("edge_media_preview_like"))
        if node.get("like_and_view_counts_disabled"):
            likes = None
        comments = _count(node.get("edge_media_to_comment"))
        views = _number(node.get("video_play_count")) if is_video else None
        if views is None and is_video:
            views = _number(node.get("video_view_count"))
        if views == 0 and ((likes or 0) > 0 or (comments or 0) > 0):
            # Instagram sometimes returns a literal zero when the logged-out
            # response withholds plays; storing it as real data is misleading.
            views = None
        posts.append(CreatorPost(
            platform="instagram",
            external_id=external_id,
            url=f"https://www.instagram.com/{path}/{shortcode}/",
            title=(caption or f"Instagram post by @{username}")[:200],
            body=caption or f"Instagram post by @{username}",
            author=display_name,
            author_handle=username,
            author_url=account_url,
            avatar_url=profile_pic,
            thumbnail_url=thumbnail,
            occurred_at=_timestamp(node.get("taken_at_timestamp")),
            views=views,
            likes=likes,
            comments=comments,
            follower_count=follower_count,
            raw={
                "collection_method": "instagram_public_web",
                "shortcode": shortcode,
                "post_type": product_type or ("video" if is_video else "image"),
                "is_video": is_video,
                "is_verified": bool(user.get("is_verified")),
                "profile_pic_url": profile_pic,
            },
        ))
    return posts


def instagram_posts_from_embed(html: str, account_url: str, handle: str, *, limit: int = _MAX_POSTS) -> list[CreatorPost]:
    """Decode Instagram's public embed context as JSON, without running scripts."""
    for match in re.finditer(r'"contextJSON"\s*:\s*', html or ""):
        try:
            encoded, _ = json.JSONDecoder().raw_decode(html[match.end():])
            context = json.loads(encoded).get("context", {})
        except (TypeError, ValueError, AttributeError):
            continue
        if not isinstance(context, dict):
            continue
        username = str(context.get("username") or "").lower()
        if username != handle.lower():
            continue
        media = context.get("graphql_media") or []
        nodes = [item.get("shortcode_media") for item in media if isinstance(item, dict)]
        user = {
            **context,
            "edge_followed_by": {"count": context.get("followers_count")},
            "edge_owner_to_timeline_media": {"edges": [{"node": node} for node in nodes if isinstance(node, dict)]},
        }
        posts = instagram_posts_from_user(user, account_url, limit=limit)
        for post in posts:
            post.raw["collection_method"] = "instagram_public_embed"
        if posts:
            return posts
    return []


def instagram_posts_from_feed(
    feed: dict,
    account_url: str,
    *,
    handle: str = "",
    follower_count: int | None = None,
    limit: int = _MAX_POSTS,
) -> list[CreatorPost]:
    """Normalize Instagram's public REST timeline fallback response."""
    if not isinstance(feed, dict):
        raise FetchError("Instagram 公开时间线未返回有效数据。")

    items = feed.get("items") or []
    user = feed.get("user") if isinstance(feed.get("user"), dict) else {}
    if not user and items and isinstance(items[0], dict):
        first_item_user = items[0].get("user")
        user = first_item_user if isinstance(first_item_user, dict) else {}
    if user.get("is_private"):
        raise FetchError("Instagram 账号为私密账号；自采仅支持公开账号。")

    username = str(user.get("username") or handle).strip().lstrip("@").lower()
    if not username:
        raise FetchError("Instagram 公开时间线未返回账号资料。")
    display_name = str(user.get("full_name") or username).strip()
    profile_pic = str(user.get("profile_pic_url") or "")
    if follower_count is None:
        follower_count = _number(user.get("follower_count"))
    posts: list[CreatorPost] = []

    for item in items[: max(1, limit)]:
        if not isinstance(item, dict):
            continue
        shortcode = str(item.get("code") or "").strip()
        external_id = str(item.get("pk") or item.get("id") or shortcode).strip()
        if not shortcode or not external_id:
            continue
        caption = _instagram_feed_caption(item)
        media_type = _number(item.get("media_type"))
        product_type = str(item.get("product_type") or "")
        is_video = media_type == 2 or product_type == "clips"
        path = "reel" if product_type == "clips" else "p"
        likes = _number(item.get("like_count"))
        comments = _number(item.get("comment_count"))
        shares = _number(item.get("reshare_count"))
        if shares is None:
            shares = _number(item.get("share_count"))
        views = None
        if is_video:
            for key in ("play_count", "view_count", "video_view_count"):
                views = _number(item.get(key))
                if views is not None:
                    break
        if views == 0 and ((likes or 0) > 0 or (comments or 0) > 0):
            views = None
        posts.append(CreatorPost(
            platform="instagram",
            external_id=external_id,
            url=f"https://www.instagram.com/{path}/{shortcode}/",
            title=(caption or f"Instagram post by @{username}")[:200],
            body=caption or f"Instagram post by @{username}",
            author=display_name,
            author_handle=username,
            author_url=account_url,
            avatar_url=profile_pic,
            thumbnail_url=_instagram_feed_thumbnail(item),
            occurred_at=_timestamp(item.get("taken_at")),
            views=views,
            likes=likes,
            comments=comments,
            shares=shares,
            follower_count=follower_count,
            raw={
                "collection_method": "instagram_public_timeline",
                "shortcode": shortcode,
                "post_type": product_type or str(media_type or "unknown"),
                "is_video": is_video,
                "is_verified": bool(user.get("is_verified")),
                "profile_pic_url": profile_pic,
            },
        ))
    return posts


def _instagram_html_nodes(html: str) -> tuple[dict, list[dict]]:
    """Extract the public Polaris timeline embedded in an Instagram profile."""
    if not html:
        return {}, []

    script_pattern = r'<script[^>]*type=["\']application/json["\'][^>]*>(.*?)</script>'
    profile: dict = {}
    edges: list[dict] = []

    def visit(value: object) -> None:
        nonlocal profile, edges
        if isinstance(value, dict):
            candidate = value.get("xig_user_by_username")
            if isinstance(candidate, dict):
                for key in (
                    "pk", "id", "username", "full_name", "profile_pic_url",
                    "is_private", "is_verified", "follower_count",
                ):
                    if candidate.get(key) is not None:
                        profile[key] = candidate[key]
                connection = candidate.get("polaris_ordered_timeline_connection")
                if isinstance(connection, dict) and isinstance(connection.get("edges"), list):
                    candidate_edges = connection["edges"]
                    if len(candidate_edges) >= len(edges):
                        edges = candidate_edges
            connection = value.get("polaris_ordered_timeline_connection")
            if isinstance(connection, dict) and isinstance(connection.get("edges"), list):
                candidate_edges = connection["edges"]
                if len(candidate_edges) >= len(edges):
                    edges = candidate_edges
            for child in value.values():
                visit(child)
        elif isinstance(value, list):
            for child in value:
                visit(child)

    for match in re.finditer(script_pattern, html, flags=re.I | re.S):
        raw = unescape(match.group(1)).strip()
        if not raw:
            continue
        try:
            visit(json.loads(raw))
        except (TypeError, ValueError, json.JSONDecodeError):
            continue
    return profile, edges


def _instagram_html_date(value: str) -> str | None:
    match = re.search(
        r"\bon\s+([A-Za-z]+\s+\d{1,2},\s+\d{4})\b",
        value or "",
        flags=re.I,
    )
    if not match:
        return None
    try:
        return datetime.strptime(match.group(1), "%B %d, %Y").replace(
            tzinfo=timezone.utc,
            hour=12,
        ).isoformat()
    except ValueError:
        return None


def _instagram_html_meta_content(html: str, property_name: str) -> str:
    for tag_match in re.finditer(r"<meta\b[^>]*>", html or "", flags=re.I | re.S):
        attributes: dict[str, str] = {}
        for attr_match in re.finditer(
            r"([\w:-]+)\s*=\s*([\"'])(.*?)\2",
            tag_match.group(0),
            flags=re.I | re.S,
        ):
            attributes[attr_match.group(1).lower()] = unescape(attr_match.group(3))
        if attributes.get("property", "").lower() == property_name.lower():
            return attributes.get("content", "").strip()
    return ""


def _instagram_shortcode_id(shortcode: str) -> str:
    """Decode Instagram's base64-like shortcode into its numeric media id."""
    value = 0
    try:
        for char in shortcode:
            value = (value << 6) + _INSTAGRAM_SHORTCODE_ALPHABET.index(char)
    except (TypeError, ValueError):
        return ""
    return str(value) if value else ""


class _InstagramAnchorParser(HTMLParser):
    """Read post links and their image metadata from rendered profile HTML."""

    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.posts: list[dict[str, str]] = []
        self._anchor: dict[str, str] | None = None

    def _finish_anchor(self) -> None:
        if self._anchor is None:
            return
        self._anchor["text"] = " ".join(self._anchor["text"].split())
        self.posts.append(self._anchor)
        self._anchor = None

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        values = {key.lower(): value or "" for key, value in attrs}
        if tag.lower() == "a":
            href = unescape(values.get("href", "")).strip()
            match = re.search(r"/(p|reel|reels)/([A-Za-z0-9_-]+)(?:[/?#]|$)", href, flags=re.I)
            if match:
                self._finish_anchor()
                self._anchor = {
                    "path": match.group(1).lower(),
                    "shortcode": match.group(2),
                    "href": href,
                    "text": "",
                    "alt": "",
                    "image_url": "",
                }
        elif tag.lower() == "img" and self._anchor is not None:
            if not self._anchor["alt"]:
                self._anchor["alt"] = unescape(values.get("alt", "")).strip()
            if not self._anchor["image_url"]:
                self._anchor["image_url"] = unescape(
                    values.get("src", "") or values.get("data-src", "")
                ).strip()

    def handle_data(self, data: str) -> None:
        if self._anchor is not None:
            self._anchor["text"] += data

    def handle_endtag(self, tag: str) -> None:
        if tag.lower() == "a":
            self._finish_anchor()


def _instagram_html_anchor_posts(html: str) -> tuple[str, list[dict[str, str]]]:
    parser = _InstagramAnchorParser()
    try:
        parser.feed(html or "")
        parser.close()
        parser._finish_anchor()
    except (TypeError, ValueError):
        return "", []

    # Instagram repeats each post link in responsive/SEO markup. Preserve the
    # first, most complete metadata for each shortcode.
    unique: dict[str, dict[str, str]] = {}
    for item in parser.posts:
        shortcode = item.get("shortcode", "")
        if not shortcode:
            continue
        previous = unique.get(shortcode)
        item_score = len(item.get("alt", "")) + len(item.get("image_url", ""))
        previous_score = len(previous.get("alt", "")) + len(previous.get("image_url", "")) if previous else -1
        if item_score > previous_score:
            unique[shortcode] = item

    display_name = ""
    for item in unique.values():
        alt = item.get("alt", "")
        match = re.search(r"(?:Photo|Video)\s+by\s+(.+?)\s+on\s+", alt, flags=re.I)
        if match:
            display_name = match.group(1).strip()
            break
    return display_name, list(unique.values())


def instagram_posts_from_html(
    html: str,
    account_url: str,
    handle: str,
    *,
    limit: int = _MAX_POSTS,
) -> list[CreatorPost]:
    """Normalize public posts from Instagram's server-rendered profile HTML."""
    profile, edges = _instagram_html_nodes(html)
    username = str(profile.get("username") or handle).strip().lstrip("@").lower()
    if profile.get("is_private"):
        raise FetchError("Instagram 账号为私密账号；自采仅支持公开账号。")

    display_name = str(profile.get("full_name") or username).strip()
    profile_pic = str(profile.get("profile_pic_url") or "")
    follower_count = _number(profile.get("follower_count"))
    if follower_count is None:
        follower_count = _instagram_followers_from_og(
            _instagram_html_meta_content(html, "og:description")
        )
    posts: list[CreatorPost] = []
    seen: set[str] = set()
    for edge in edges[: max(1, limit)]:
        node = edge.get("node") if isinstance(edge, dict) else None
        if not isinstance(node, dict):
            continue
        shortcode = str(node.get("code") or node.get("shortcode") or "").strip()
        external_id = str(node.get("pk") or node.get("id") or shortcode).strip()
        if not shortcode or not external_id or external_id in seen:
            continue
        seen.add(external_id)
        caption_value = node.get("caption")
        caption = (
            str(caption_value.get("text") or "").strip()
            if isinstance(caption_value, dict)
            else str(caption_value or "").strip()
        )
        accessibility = str(node.get("accessibility_caption") or "").strip()
        media_type = _number(node.get("media_type"))
        product_type = str(node.get("product_type") or "")
        is_video = "Video" in str(node.get("__typename") or "") or media_type == 2
        path = "reel" if product_type == "clips" else "p"
        posts.append(CreatorPost(
            platform="instagram",
            external_id=external_id,
            url=f"https://www.instagram.com/{path}/{shortcode}/",
            title=(caption or f"Instagram post by @{username}")[:200],
            body=caption or f"Instagram post by @{username}",
            author=display_name,
            author_handle=username,
            author_url=account_url,
            avatar_url=profile_pic,
            thumbnail_url=str(node.get("display_uri") or ""),
            occurred_at=_instagram_html_date(accessibility),
            follower_count=follower_count,
            raw={
                "collection_method": "instagram_public_html",
                "shortcode": shortcode,
                "post_type": product_type or ("video" if is_video else "image"),
                "is_video": is_video,
                "is_verified": bool(profile.get("is_verified")),
                "profile_pic_url": profile_pic,
                "accessibility_caption": accessibility,
            },
        ))

    if posts:
        return posts

    # Some logged-out responses omit the Polaris JSON and expose only the
    # server-rendered post anchors/images. This is still public metadata and
    # remains available when Instagram returns 401 for its legacy APIs.
    dom_name, anchor_posts = _instagram_html_anchor_posts(html)
    if dom_name and display_name == username:
        display_name = dom_name
    for item in anchor_posts[: max(1, limit)]:
        shortcode = item.get("shortcode", "").strip()
        if not shortcode or shortcode in seen:
            continue
        seen.add(shortcode)
        path = "reel" if item.get("path", "").lower() in {"reel", "reels"} else "p"
        alt = item.get("alt", "").strip()
        caption = alt or item.get("text", "").strip()
        is_video = item.get("path", "").lower() in {"reel", "reels"} or alt.lower().startswith("video ")
        posts.append(CreatorPost(
            platform="instagram",
            external_id=_instagram_shortcode_id(shortcode) or shortcode,
            url=f"https://www.instagram.com/{path}/{shortcode}/",
            title=(caption or f"Instagram post by @{username}")[:200],
            body=caption or f"Instagram post by @{username}",
            author=display_name,
            author_handle=username,
            author_url=account_url,
            avatar_url=profile_pic,
            thumbnail_url=item.get("image_url", ""),
            occurred_at=_instagram_html_date(alt or item.get("text", "")),
            follower_count=follower_count,
            raw={
                "collection_method": "instagram_public_html_dom",
                "shortcode": shortcode,
                "post_type": "video" if is_video else "image",
                "is_video": is_video,
                "is_verified": bool(profile.get("is_verified")),
                "profile_pic_url": profile_pic,
                "accessibility_caption": alt,
                "media_url": item.get("image_url", ""),
            },
        ))
    return posts


def instagram_posts_from_responses(
    result: dict,
    account_url: str,
    handle: str,
    *,
    limit: int = _MAX_POSTS,
) -> list[CreatorPost]:
    """Prefer the profile response and fall back to the public timeline."""
    if (result or {}).get("unavailable"):
        raise FetchError("Instagram 当前未公开提供此账号主页。")
    profile_status = _number((result or {}).get("profile_status")) or 0
    user = (((result or {}).get("profile_data") or {}).get("data") or {}).get("user")
    if profile_status == 200 and isinstance(user, dict) and user.get("username"):
        posts = instagram_posts_from_user(user, account_url, limit=limit)
        if posts:
            return posts

    feed_status = _number((result or {}).get("feed_status")) or 0
    feed = (result or {}).get("feed_data")
    if feed_status == 200 and isinstance(feed, dict):
        follower_count = _instagram_followers_from_og(str((result or {}).get("og_description") or ""))
        posts = instagram_posts_from_feed(
            feed,
            account_url,
            handle=handle,
            follower_count=follower_count,
            limit=limit,
        )
        if posts:
            return posts

    # Instagram may reject the legacy logged-out JSON endpoints with 401/429
    # while embedding the same public timeline in profile HTML.
    html_posts = instagram_posts_from_html(
        str((result or {}).get("html") or ""),
        account_url,
        handle,
        limit=limit,
    )
    if html_posts:
        return html_posts

    raise FetchError(
        "Instagram 公开接口采集失败："
        f"profile HTTP {profile_status or 'unknown'}，"
        f"timeline HTTP {feed_status or 'unknown'}。"
    )


class InstagramWorkerPending(FetchError):
    """Public HTML was insufficient, so a separate worker must render the account."""


def collect_instagram_public(account_url: str, handle: str, *, limit: int = _MAX_POSTS,
                             external_fallback: bool = False) -> list[CreatorPost]:
    """Load one public Instagram profile through the logged-out web client."""
    # The profile HTML remains public even when Instagram rejects the older
    # /api/v1 endpoints. Use its embedded Polaris timeline first so public
    # monitoring does not require a login or access token.
    errors = []
    try:
        html = fetch_text(
            f"https://www.instagram.com/{handle}/",
            timeout=30,
            headers={"Accept-Language": "en-US,en;q=0.9"},
        )
        html_posts = instagram_posts_from_html(html, account_url, handle, limit=limit)
        if html_posts:
            return html_posts
    except FetchError as exc:
        # Keep the browser/API fallback for temporary HTML challenges or an
        # account whose page uses a different response shape.
        errors.append(str(exc))

    try:
        html = fetch_text(f"https://www.instagram.com/{handle}/embed/", timeout=25)
        posts = instagram_posts_from_embed(html, account_url, handle, limit=limit)
        if posts:
            return posts
    except FetchError as exc:
        errors.append(str(exc))

    if external_fallback:
        raise InstagramWorkerPending("已排队，由独立工作机读取公开主页。")
    result = run_browser_job("instagram", {"handle": handle, "limit": limit})

    try:
        return instagram_posts_from_responses(result, account_url, handle, limit=limit)
    except FetchError as exc:
        raise FetchError("; ".join([*errors, str(exc)])) from exc


def _instagram_browser_result(handle: str, limit: int, *, constrained: bool) -> dict:
    try:
        from playwright.sync_api import TimeoutError as PlaywrightTimeoutError
        from playwright.sync_api import sync_playwright
    except ImportError as exc:
        raise FetchError("Instagram 自采需要 Playwright/Chromium；当前运行环境未安装。") from exc

    try:
        with sync_playwright() as playwright:
            browser = playwright.chromium.launch(
                headless=True,
                args=chromium_args(constrained),
            )
            context = None
            try:
                context = browser.new_context(user_agent=_BROWSER_USER_AGENT, locale="en-US")
                restrict_resources(context)
                context.set_default_timeout(15_000)
                page = context.new_page()
                page.goto(
                    f"https://www.instagram.com/{handle}/",
                    wait_until="domcontentloaded",
                    timeout=45_000,
                )
                page.wait_for_timeout(2_000)
                result = page.evaluate(
                    """
                    async ({handle, appId, limit}) => {
                      const headers = {
                        "X-IG-App-ID": appId,
                        "X-Requested-With": "XMLHttpRequest"
                      };
                      const parseJson = async (response) => {
                        try { return await response.json(); } catch (_) { return null; }
                      };
                      const visible = document.body?.innerText || "";
                      if (visible.includes("Profile isn't available") || visible.includes("Sorry, this page isn't available")) {
                        return {unavailable: true};
                      }
                      const profileResponse = await fetch(
                        `/api/v1/users/web_profile_info/?username=${encodeURIComponent(handle)}`,
                        {
                          credentials: "same-origin",
                          headers
                        }
                      );
                      const profileData = await parseJson(profileResponse);
                      const profileUser = profileData?.data?.user;
                      let feedResponse = null;
                      let feedData = null;
                      if (profileResponse.status !== 200 || !profileUser?.username) {
                        feedResponse = await fetch(
                          `/api/v1/feed/user/${encodeURIComponent(handle)}/username/?count=${limit}`,
                          {credentials: "same-origin", headers}
                        );
                        feedData = await parseJson(feedResponse);
                        if (feedResponse.status !== 200) {
                          const html = document.documentElement?.innerHTML || "";
                          const profileId = html.match(/"profile_id":"?(\\d+)"?/)?.[1];
                          if (profileId) {
                            feedResponse = await fetch(
                              `/api/v1/feed/user/${profileId}/?count=${limit}`,
                              {credentials: "same-origin", headers}
                            );
                            feedData = await parseJson(feedResponse);
                          }
                        }
                      }
                      return {
                        profile_status: profileResponse.status,
                        profile_data: profileData,
                        feed_status: feedResponse?.status || 0,
                        feed_data: feedData,
                        og_description: document.querySelector('meta[property="og:description"]')?.content || "",
                        html: document.documentElement?.outerHTML || ""
                      };
                    }
                    """,
                    {"handle": handle, "appId": _INSTAGRAM_APP_ID, "limit": max(1, limit)},
                )
            finally:
                try:
                    if context is not None:
                        context.close()
                except Exception:
                    pass
                try:
                    browser.close()
                except Exception:
                    pass
    except PlaywrightTimeoutError as exc:
        raise FetchError("Instagram 公开主页请求 timed out。") from exc
    except FetchError:
        raise
    except Exception as exc:
        raise FetchError(f"Instagram 公开主页采集失败：{exc}") from exc

    return result


def _json_script(html: str, script_id: str) -> dict:
    pattern = rf'<script[^>]*\bid=["\']{re.escape(script_id)}["\'][^>]*>(.*?)</script>'
    match = re.search(pattern, html or "", flags=re.I | re.S)
    if not match:
        raise FetchError(f"页面缺少 {script_id} 结构化数据。")
    try:
        value = json.loads(match.group(1))
    except json.JSONDecodeError as exc:
        raise FetchError(f"{script_id} 结构化数据无法解析。") from exc
    if not isinstance(value, dict):
        raise FetchError(f"{script_id} 结构化数据格式异常。")
    return value


def _tiktok_profile(account_url: str) -> dict:
    html = fetch_text(
        account_url,
        timeout=30,
        headers={
            "User-Agent": _BROWSER_USER_AGENT,
            "Accept-Language": "en-US,en;q=0.9",
        },
    )
    hydration = _json_script(html, "__UNIVERSAL_DATA_FOR_REHYDRATION__")
    scope = hydration.get("__DEFAULT_SCOPE__") or {}
    detail = scope.get("webapp.user-detail") if isinstance(scope, dict) else None
    user_info = (detail or {}).get("userInfo") if isinstance(detail, dict) else None
    if not isinstance(user_info, dict):
        raise FetchError("TikTok 公开主页未返回账号资料。")
    return user_info


def _tiktok_playlist(account_url: str, limit: int) -> list[dict]:
    try:
        import yt_dlp
    except ImportError as exc:
        raise FetchError("TikTok 自采需要 yt-dlp；当前运行环境未安装。") from exc

    options = {
        "quiet": True,
        "no_warnings": True,
        "extract_flat": True,
        "skip_download": True,
        "playlistend": max(1, limit),
        "socket_timeout": 35,
        "retries": 2,
        "extractor_retries": 2,
    }
    try:
        with yt_dlp.YoutubeDL(options) as downloader:
            result = downloader.extract_info(account_url, download=False)
    except Exception as exc:
        raise FetchError(f"TikTok 公开账号采集失败：{exc}") from exc
    entries = (result or {}).get("entries") if isinstance(result, dict) else None
    return [item for item in (entries or []) if isinstance(item, dict)][: max(1, limit)]


def tiktok_posts_from_data(
    profile: dict,
    entries: list[dict],
    account_url: str,
    *,
    profile_error: str = "",
) -> list[CreatorPost]:
    """Normalize TikTok profile hydration and yt-dlp playlist entries."""
    user = profile.get("user") if isinstance(profile, dict) else {}
    stats = (profile.get("statsV2") or profile.get("stats")) if isinstance(profile, dict) else {}
    user = user if isinstance(user, dict) else {}
    stats = stats if isinstance(stats, dict) else {}
    if user.get("privateAccount") or user.get("secret"):
        raise FetchError("TikTok 账号为私密账号；自采仅支持公开账号。")

    profile_handle = str(user.get("uniqueId") or "").strip().lower()
    profile_name = str(user.get("nickname") or profile_handle).strip()
    follower_count = _number(stats.get("followerCount"))
    profile_pic = str(user.get("avatarMedium") or user.get("avatarThumb") or "")
    posts: list[CreatorPost] = []

    for item in entries:
        external_id = str(item.get("id") or "").strip()
        if not external_id:
            continue
        handle = str(item.get("uploader") or profile_handle).strip().lstrip("@").lower()
        author = str(item.get("channel") or profile_name or handle).strip()
        description = str(item.get("description") or item.get("title") or "").strip()
        url = str(item.get("webpage_url") or item.get("url") or "").strip()
        if not url.startswith("http"):
            url = f"https://www.tiktok.com/@{handle}/video/{external_id}"
        posts.append(CreatorPost(
            platform="tiktok",
            external_id=external_id,
            url=url,
            title=(description or f"TikTok video by @{handle}")[:200],
            body=description or f"TikTok video by @{handle}",
            author=author,
            author_handle=handle,
            author_url=account_url,
            avatar_url=_first_thumbnail(item) or profile_pic,
            occurred_at=_timestamp(item.get("timestamp")),
            views=_number(item.get("view_count")),
            likes=_number(item.get("like_count")),
            comments=_number(item.get("comment_count")),
            shares=_number(item.get("repost_count")),
            follower_count=follower_count,
            raw={
                "collection_method": "tiktok_public_web_ytdlp",
                "duration": _number(item.get("duration")),
                "save_count": _number(item.get("save_count")),
                "is_verified": bool(user.get("verified")),
                "profile_pic_url": profile_pic,
                "profile_error": profile_error,
            },
        ))
    return posts


def _tiktok_embed_posts(account_url: str, handle: str, limit: int) -> list[CreatorPost]:
    path = f"/embed/@{handle}"
    html = fetch_text(f"https://www.tiktok.com{path}", timeout=15)
    state = _json_script(html, "__FRONTITY_CONNECT_STATE__")
    feed = state.get("source", {}).get("data", {}).get(path) or {}
    user = feed.get("userInfo") or {}
    videos = feed.get("videoList")
    if (feed.get("isError") or user.get("privateAccount") or not isinstance(videos, list)
            or str(user.get("uniqueId", "")).casefold() != handle.casefold()):
        raise FetchError("TikTok 未提供该账号的公开嵌入视频列表。")
    profile = {"user": user, "stats": user}
    entries = []
    failures = 0
    for video in videos[:limit]:
        if video.get("privateItem"):
            continue
        video_id = str(video.get("id") or "")
        if not video_id.isdecimal():
            failures += 1
            continue
        url = f"https://www.tiktok.com/@{handle}/video/{video_id}"
        try:
            state = _json_script(fetch_text(url, timeout=10), "__UNIVERSAL_DATA_FOR_REHYDRATION__")
            detail = state.get("__DEFAULT_SCOPE__", {}).get("webapp.video-detail", {})
            item = (detail.get("itemInfo") or {}).get("itemStruct") or {}
            if str(item.get("id")) != video_id or not _timestamp(item.get("createTime")):
                raise FetchError("TikTok 未返回视频发布时间。")
        except FetchError:
            failures += 1
            continue
        stats = item.get("statsV2") or item.get("stats") or {}
        entries.append({
            "id": video_id, "webpage_url": url, "description": item.get("desc") or video.get("desc"),
            "timestamp": item["createTime"], "thumbnail": video.get("coverUrl"),
            "view_count": stats.get("playCount", video.get("playCount")), "like_count": stats.get("diggCount"),
            "comment_count": stats.get("commentCount"), "repost_count": stats.get("shareCount"),
        })
    posts = tiktok_posts_from_data(profile, entries, account_url)
    for post, entry in zip(posts, entries):
        post.raw["collection_method"] = "tiktok_public_embed"
        post.thumbnail_url = entry["thumbnail"] or ""
        post.avatar_url = user.get("avatarThumbUrl") or ""
    if failures:
        message = f"TikTok 有 {failures} 条公开视频详情未能读取。"
        if not posts:
            raise FetchError(message)
        return CollectionBatch(posts, status="partial", error=message)
    return posts


def collect_tiktok_public(account_url: str, handle: str, *, limit: int = _MAX_POSTS) -> list[CreatorPost]:
    """Load one public TikTok account without paid data providers."""
    profile: dict = {}
    profile_error = ""
    try:
        profile = _tiktok_profile(f"https://www.tiktok.com/@{handle}")
    except Exception as exc:
        # yt-dlp can still return post metrics even when profile hydration is
        # temporarily unavailable, so retain the partial result.
        profile_error = str(exc)[:300]

    try:
        entries = _tiktok_playlist(f"https://www.tiktok.com/@{handle}", limit)
    except FetchError as exc:
        profile_error = str(exc)
        entries = []
    posts = tiktok_posts_from_data(profile, entries, account_url, profile_error=profile_error)
    if posts and all(post.occurred_at for post in posts):
        return posts
    stats = (profile.get("statsV2") or profile.get("stats")) if isinstance(profile, dict) else {}
    expected = _number((stats or {}).get("videoCount")) if isinstance(stats, dict) else None
    if expected == 0 and not posts:
        return []
    try:
        embedded = _tiktok_embed_posts(account_url, handle, limit)
    except FetchError as exc:
        if posts:
            return CollectionBatch(posts, status="partial", error=str(exc))
        raise
    if not embedded and (posts or expected):
        raise FetchError("TikTok 账号存在公开视频，但未能读取视频详情。")
    if posts:
        by_id = {post.external_id: post for post in posts}
        by_id.update((post.external_id, post) for post in embedded)
        return CollectionBatch(by_id.values(), status=getattr(embedded, "status", "ok"), error=getattr(embedded, "error", ""))
    return embedded
