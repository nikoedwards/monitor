"""Read the latest published posts from a configured brand account."""
from __future__ import annotations

import json
import re
from datetime import datetime, timezone
from urllib.error import HTTPError
from urllib.parse import parse_qs, urlencode, urlparse

from ..fetchers import FetchError, fetch_json
from ..instagram_accounts import profile_handle
from ..util import clean_text
from .creators import creator_credential
from .creators.base import CreatorPost
from .creators.x_api import XApiCreatorProvider
from .public_social import _instagram_shortcode_id
from .social_discovery import facebook_public_posts, indexed_public_posts, linkedin_public_posts


class AccountAPIError(FetchError):
    def __init__(self, status, message):
        super().__init__(message)
        self.status = status


def _get(url, headers):
    try:
        value = fetch_json(url, headers=headers, timeout=15)
    except FetchError as exc:
        error = exc.__cause__
        if not isinstance(error, HTTPError):
            raise
        graph_code = None
        if urlparse(url).hostname == "graph.facebook.com":
            try:
                graph_code = json.loads(error.read(8192))["error"]["code"]
            except (ValueError, TypeError, KeyError, OSError):
                pass
        if error.code == 401 or graph_code in {102, 190}:
            raise AccountAPIError("needs_credential", "平台拒绝了当前凭证，请在设置中更新。") from exc
        if error.code == 429 or graph_code in {4, 17, 32, 613}:
            raise AccountAPIError("blocked", "已达到平台请求频率限制，稍后重试。") from exc
        if error.code in {402, 403} or graph_code in {10, 200, 283}:
            raise AccountAPIError("blocked", f"平台限制读取此账号，请检查应用权限、主页授权或 API 配额（HTTP {error.code}）。") from exc
        raise FetchError(f"账号接口返回 HTTP {error.code}，请检查主页地址和接口配置。") from exc
    if not isinstance(value, dict) or value.get("error") or value.get("errors"):
        raise FetchError("平台未完整返回账号数据，请检查账号和读取权限。")
    return value


def _items(response, key):
    rows = response.get(key)
    if not isinstance(rows, list) or any(not isinstance(row, dict) for row in rows):
        raise FetchError("平台未返回预期的帖子列表。")
    return rows


def _x_posts(handle, account_url, headers):
    base = "https://api.x.com/2/users"
    user = _get(f"{base}/by/username/{handle}?user.fields=protected", headers).get("data") or {}
    user_id = str(user.get("id") or "")
    if not user_id.isdecimal() or str(user.get("username", "")).lower() != handle.lower():
        raise FetchError("X 未返回匹配的账号，请检查用户名。")
    if user.get("protected"):
        raise AccountAPIError("blocked", "该 X 账号已设置为私密。")
    params = urlencode({"max_results": 25, "exclude": "retweets", "tweet.fields": "created_at,author_id,public_metrics,attachments",
                        "expansions": "attachments.media_keys", "media.fields": "type,url,preview_image_url"})
    feed = _get(f"{base}/{user_id}/tweets?{params}", headers)
    if "data" not in feed and (feed.get("meta") or {}).get("result_count") == 0:
        return []
    posts = []
    media = {str(row["media_key"]): row for row in (feed.get("includes") or {}).get("media", []) if row.get("media_key")}
    for item in _items(feed, "data"):
        if item.get("author_id") != user_id or not item.get("created_at"):
            raise FetchError("X 帖子缺少匹配的作者或发布时间。")
        post = XApiCreatorProvider._normalize(item, {user_id: user}, media, f"from:{handle}")
        if not post or not post.external_id.isdecimal():
            raise FetchError("X 帖子缺少有效 ID。")
        posts.append(post)
    return posts


def _facebook_posts(handle, account_url, headers):
    base = "https://graph.facebook.com/v25.0"
    # Resolve the configured Page before reading its own published posts.
    page = _get(f"{base}/{handle}?fields=id,name", headers)
    page_id = str(page.get("id") or "")
    if not page_id.isdecimal():
        raise FetchError("Facebook 未返回主页 ID，请检查主页链接和读取权限。")
    fields = "id,message,story,permalink_url,created_time,full_picture"
    feed = _get(f"{base}/{page_id}/published_posts?fields={fields}&limit=25", headers)
    posts = []
    for item in _items(feed, "data"):
        post_id = str(item.get("id") or "")
        if not post_id.startswith(page_id + "_") or not item.get("permalink_url") or not item.get("created_time"):
            raise FetchError("Facebook 帖子缺少匹配的主页 ID、原文链接或发布时间。")
        body = clean_text(item.get("message") or item.get("story"))
        posts.append(CreatorPost(
            platform="facebook", external_id=post_id, author=page.get("name") or handle,
            author_handle=handle, author_url=account_url, url=item["permalink_url"],
            title=body[:200], body=body, thumbnail_url=item.get("full_picture") or "",
            occurred_at=datetime.fromisoformat(item["created_time"].replace("Z", "+00:00")).isoformat(),
            raw={"provider": "facebook_graph"},
        ))
    return posts


def instagram_discovery_posts(conn, account_url, actor_id):
    handle = profile_handle(account_url)
    if not handle or not re.fullmatch(r"[0-9]{1,32}", actor_id):
        raise ValueError("请检查 Instagram 主页和已授权专业账号的数字 ID。")
    token = creator_credential(conn, "meta_access_token") or creator_credential(conn, "facebook_access_token")
    if not token:
        raise AccountAPIError("needs_credential", "请在设置中填写有 Instagram Business Discovery 权限的 Meta 用户令牌。")
    fields = "id,username,caption,permalink,timestamp,like_count,comments_count"
    query = urlencode({"fields": f"business_discovery.username({handle}){{id,username,media.limit(12){{{fields}}}}}"})
    response = _get(f"https://graph.facebook.com/v25.0/{actor_id}?{query}", {"Authorization": f"Bearer {token}"})
    account = response.get("business_discovery") or {}
    if str(account.get("username") or "").lower() != handle:
        raise AccountAPIError("blocked", "Meta 未返回匹配的专业账号，请核实地区官网链接和账号类型。")
    posts = []
    for item in _items(account.get("media") or {}, "data"):
        match = re.fullmatch(rf"https://(?:www\.)?instagram\.com/(?:{re.escape(handle)}/)?(?:p|reel|tv)/([A-Za-z0-9_-]+)/?", item.get("permalink") or "", re.I)
        if not match or str(item.get("username") or "").lower() != handle:
            continue
        try:
            published = datetime.fromisoformat(str(item.get("timestamp")).replace("Z", "+00:00"))
        except ValueError:
            continue
        if published.tzinfo is None:
            continue
        body = clean_text(item.get("caption"))
        posts.append(CreatorPost(
            platform="instagram", external_id=_instagram_shortcode_id(match[1]) or match[1],
            author=handle, author_handle=handle, author_url=account_url, url=item["permalink"],
            title=body[:200], body=body, occurred_at=published.isoformat(),
            likes=item.get("like_count"), comments=item.get("comments_count"),
            raw={"provider": "instagram_business_discovery", "meta_media_id": item.get("id")},
        ))
    if not posts:
        raise AccountAPIError("blocked", "Meta 未返回可验证作者、原帖链接和发布时间的媒体。")
    return posts


def _linkedin_posts(handle, account_url, headers):
    base = "https://api.linkedin.com/rest"
    headers = {**headers, "LinkedIn-Version": "202606", "X-Restli-Protocol-Version": "2.0.0", "X-RestLi-Method": "FINDER"}
    organization_id = handle
    name = handle
    if not handle.isdecimal():
        lookup = _get(f"{base}/organizations?q=vanityName&vanityName={handle}", headers)
        org = next((row for row in _items(lookup, "elements") if str(row.get("vanityName")).lower() == handle.lower()), {})
        organization_id = str(org.get("id") or "")
        name = org.get("localizedName") or handle
    if not organization_id.isdecimal():
        raise FetchError("LinkedIn 未返回匹配的公司 ID，请检查公司主页和组织读取权限。")
    author = f"urn:li:organization:{organization_id}"
    params = urlencode({"q": "author", "author": author, "count": 25, "sortBy": "CREATED"})
    feed = _get(f"{base}/posts?{params}", headers)
    posts = []
    for item in _items(feed, "elements"):
        if item.get("author") != author:
            raise FetchError("LinkedIn 返回的作者与配置的公司不符。")
        if not item.get("lifecycleState") or not item.get("visibility"):
            raise FetchError("LinkedIn 未返回帖子的发布状态或可见范围。")
        if item.get("lifecycleState") != "PUBLISHED" or item.get("visibility") != "PUBLIC":
            continue
        urn = str(item.get("id") or "")
        published = item.get("publishedAt") or item.get("createdAt")
        if not re.fullmatch(r"urn:li:(?:ugcPost|share):[0-9]+", urn) or not published:
            raise FetchError("LinkedIn 帖子缺少有效 ID 或发布时间。")
        body = clean_text(item.get("commentary"))
        posts.append(CreatorPost(
            platform="linkedin", external_id=urn, author=name, author_handle=handle,
            author_url=account_url, url=f"https://www.linkedin.com/feed/update/{urn}/",
            title=body[:200], body=body, occurred_at=datetime.fromtimestamp(published / 1000, timezone.utc).isoformat(),
            raw={"provider": "linkedin_posts"},
        ))
    return posts


def collect_api_account(conn, platform, url, link_id, website=""):
    parsed = urlparse(url)
    path = parsed.path.strip("/")
    if platform == "x":
        hosts, pattern = ("x.com", "twitter.com"), r"@?([A-Za-z0-9_]{1,15})"
        key, collect = "x_bearer_token", _x_posts
    elif platform == "linkedin":
        hosts, pattern = ("linkedin.com",), r"company/([A-Za-z0-9_-]+)(?:/posts)?"
        key, collect = "linkedin_access_token", _linkedin_posts
    else:
        hosts, pattern = ("facebook.com", "fb.com"), r"([A-Za-z0-9.]+)(?:/posts)?"
        if path == "profile.php":
            path = (parse_qs(parsed.query).get("id") or [""])[0]
            if not path.isdecimal():
                raise ValueError("Facebook 主页缺少数字 ID。")
        key, collect = "facebook_access_token", _facebook_posts
    host = parsed.hostname or ""
    match = re.fullmatch(pattern, path)
    if not match or not any(host == domain or host.endswith("." + domain) for domain in hosts):
        raise ValueError(f"请配置有效的 {platform} 账号主页链接。")
    token = creator_credential(conn, key)
    if platform == "facebook":
        token = creator_credential(conn, "meta_access_token") or token
    if not token:
        if platform == "linkedin":
            return linkedin_public_posts(match[1], website)
        if platform == "facebook":
            try:
                page_posts = facebook_public_posts(match[1])
            except FetchError:
                page_posts = None
            if page_posts:
                return page_posts
        known = {}
        for row in conn.execute(
            "SELECT url, raw_json FROM records WHERE source_id = 'social_accounts' AND link_id = ? "
            "ORDER BY occurred_at DESC LIMIT 64", (link_id,),
        ):
            try:
                raw = json.loads(row["raw_json"] or "{}")
            except (TypeError, ValueError):
                continue
            if isinstance(raw, dict) and raw.get("provider") == "google_news_social" and raw.get("source_url"):
                known[raw["source_url"]] = row["url"]
        return indexed_public_posts(platform, match[1], known)
    return collect(match[1], url, {"Authorization": f"Bearer {token}"})
