"""Discover posts exposed on public company pages and in the Google News RSS index."""
from __future__ import annotations

import json
import re
from datetime import datetime, timezone
from email.utils import parsedate_to_datetime
from urllib.parse import urlencode, urlparse
from xml.etree import ElementTree as ET

from ..fetchers import FetchError, fetch_bytes, fetch_bytes_post, fetch_text
from ..post_covers import post_image_url
from ..util import clean_text
from .creators.base import CreatorPost

INDEX_LIMIT = 4


class PublicPosts(list):
    def __init__(self, posts, coverage: str, unresolved: int = 0):
        super().__init__(posts)
        self.coverage = coverage
        self.unresolved = unresolved


def linkedin_public_posts(handle: str, website: str = "") -> PublicPosts:
    company_url = f"https://www.linkedin.com/company/{handle}"
    verify_domain = ""
    try:
        html = fetch_text(company_url + "/", timeout=12)
    except FetchError as exc:
        alternate = handle.replace("-", "")
        verify_domain = (urlparse(website).hostname or "").removeprefix("www.")
        if getattr(exc.__cause__, "code", None) != 404 or alternate == handle or not verify_domain:
            raise
        handle = alternate
        company_url = f"https://www.linkedin.com/company/{handle}"
        html = fetch_text(company_url + "/", timeout=12)
    posts = {}
    matched_domain = False
    for script in re.findall(r'<script\b[^>]*type=["\']application/ld\+json["\'][^>]*>(.*?)</script>', html, re.I | re.S):
        data = json.loads(script)
        nodes = data.get("@graph", [data]) if isinstance(data, dict) else data
        for node in nodes if isinstance(nodes, list) else []:
            if isinstance(node, dict) and node.get("@type") == "Organization" and str(node.get("url", "")).lower().rstrip("/") == company_url.lower():
                sites = node.get("sameAs") or []
                if isinstance(sites, str):
                    sites = [sites]
                matched_domain |= any((urlparse(site).hostname or "").removeprefix("www.") == verify_domain for site in sites if isinstance(site, str))
            if not isinstance(node, dict) or node.get("@type") != "SocialMediaPosting":
                continue
            author = node.get("author") or {}
            if not isinstance(author, dict) or str(author.get("url", "")).lower().rstrip("/") != company_url.lower():
                continue
            url = node.get("url") or node.get("mainEntityOfPage") or ""
            parsed = urlparse(url)
            activity = re.fullmatch(r"/posts/[^/]+_.*?activity-(\d+)-[\w-]+/?", parsed.path)
            if parsed.scheme != "https" or parsed.hostname != "www.linkedin.com" or not activity:
                continue
            text = clean_text(node.get("text") or node.get("articleBody"))
            if not node.get("datePublished"):
                continue
            date = datetime.fromisoformat(node["datePublished"].replace("Z", "+00:00"))
            if not date.tzinfo:
                continue
            image = node.get("image") or node.get("thumbnailUrl")
            if isinstance(image, list):
                image = next(iter(image), None)
            if isinstance(image, dict):
                image = image.get("contentUrl") or image.get("url")
            posts[activity[1]] = CreatorPost(
                platform="linkedin", external_id=f"urn:li:activity:{activity[1]}", url=url,
                author=author.get("name") or handle, author_handle=handle, author_url=company_url,
                thumbnail_url=post_image_url("linkedin", image),
                title=text[:200], body=text, occurred_at=date.astimezone(timezone.utc).isoformat(),
                raw={"provider": "linkedin_public_company", "source_url": company_url},
            )
    if verify_domain and not matched_domain:
        raise FetchError("原 LinkedIn 公司链接失效，候选页面未能与品牌官网核对。")
    if not posts:
        raise FetchError("LinkedIn 公司公开页未提供可核对作者和发布时间的动态。")
    return PublicPosts(posts.values(), "范围：公司公开主页展示的动态。")


def _timeline_nodes(value):
    if isinstance(value, dict):
        feed = value.get("timeline_list_feed_units")
        if isinstance(feed, dict):
            for edge in feed.get("edges") or []:
                if isinstance(edge, dict) and isinstance(edge.get("node"), dict):
                    yield edge["node"]
            return
        for child in value.values():
            yield from _timeline_nodes(child)
    elif isinstance(value, list):
        for child in value:
            yield from _timeline_nodes(child)


def facebook_public_posts(handle: str) -> PublicPosts:
    page = f"https://www.facebook.com/{handle}"
    html = fetch_text(page + "/", timeout=15)
    posts = {}
    for script in re.findall(r'<script\b[^>]*type=["\']application/json["\'][^>]*>(.*?)</script>', html, re.I | re.S):
        if "timeline_list_feed_units" not in script:
            continue
        try:
            data = json.loads(script)
        except ValueError:
            continue
        for node in _timeline_nodes(data):
            if node.get("__typename") != "Story":
                continue
            identity = _post_identity("facebook", handle, node.get("permalink_url") or "")
            actors = node.get("actors") or []
            if not identity or not actors or not isinstance(actors[0], dict):
                continue
            actor = actors[0]
            if (actor.get("url") or "").lower().rstrip("/") != page.lower():
                continue
            sections = node.get("comet_sections") or {}
            story = ((sections.get("content") or {}).get("story") or {})
            message = clean_text((story.get("message") or {}).get("text"))
            timestamp = node.get("creation_time")
            if not message or not isinstance(timestamp, int) or timestamp <= 0:
                continue
            post_id, url = identity
            thumbnail = ""
            for attachment in node.get("attachments") or []:
                if not isinstance(attachment, dict):
                    continue
                media = (((attachment.get("styles") or {}).get("attachment") or {}).get("media") or {})
                for key in ("photo_image", "preferred_thumbnail", "image"):
                    image = media.get(key) or {}
                    if not isinstance(image, dict):
                        continue
                    candidate = image.get("uri") or (image.get("image") or {}).get("uri")
                    thumbnail = post_image_url("facebook", candidate)
                    if thumbnail:
                        break
                if thumbnail:
                    break
            posts[post_id] = CreatorPost(
                platform="facebook", external_id=post_id, url=url, author=actor.get("name") or handle,
                author_handle=handle, author_url=page, title=message[:200], body=message, thumbnail_url=thumbnail,
                occurred_at=datetime.fromtimestamp(timestamp, timezone.utc).isoformat(),
                raw={"provider": "facebook_public_page", "source_url": page, "date_source": "post_creation_time"},
            )
    return PublicPosts(posts.values(), "范围：Facebook 公开主页展示的原创动态。")


def _index_destinations(links: list[str], *, report_rate_limit: bool = False) -> dict[str, str]:
    """Follow only publisher links offered by the public RSS reader."""
    requests = []
    targets = {}
    context = [
        ["en-US", "US", ["WEB", "1.0"], None, None, 1, 1, "US:en", None, 1,
         None, None, None, None, None, 0, 1],
        "en-US", "US", 1, [1, 1, 1], 1, 1, None, 0, 0, None, 0,
    ]
    for index, link in enumerate(links):
        try:
            html = fetch_text(link, timeout=8)
        except FetchError as exc:
            if getattr(exc.__cause__, "code", None) == 429:
                if report_rate_limit:
                    raise
                break
            continue
        signature = re.search(r'data-n-a-sg="([^"]+)"', html)
        timestamp = re.search(r'data-n-a-ts="([0-9]+)"', html)
        if not signature or not timestamp:
            continue
        article_id = urlparse(link).path.rsplit("/", 1)[-1]
        request = ["garturlreq", context, article_id, int(timestamp[1]), signature[1]]
        requests.append(["Fbv4je", json.dumps(request), None, str(index)])
    if not requests:
        return targets
    try:
        response = fetch_bytes_post(
            "https://news.google.com/_/DotsSplashUi/data/batchexecute",
            urlencode({"f.req": json.dumps([requests])}).encode(),
            headers={"Content-Type": "application/x-www-form-urlencoded;charset=UTF-8"},
            timeout=10, max_bytes=100_000,
        )
        for line in response.splitlines():
            if not line.startswith(b"["):
                continue
            for row in json.loads(line):
                if len(row) < 7 or row[:2] != ["wrb.fr", "Fbv4je"] or not isinstance(row[2], str):
                    continue
                result = json.loads(row[2])
                index = str(row[6])
                if index.isdecimal() and int(index) < len(links) and result[:1] == ["garturlres"] and isinstance(result[1], str):
                    targets[links[int(index)]] = result[1]
    except FetchError as exc:
        if report_rate_limit and getattr(exc.__cause__, "code", None) == 429:
            raise
    except (ValueError, IndexError, TypeError):
        pass
    return targets


def _post_identity(platform, handle, url):
    parsed = urlparse(url)
    if parsed.scheme != "https":
        return None
    if platform == "x" and parsed.hostname in {"x.com", "www.x.com", "twitter.com", "www.twitter.com"}:
        match = re.fullmatch(r"/([\w]+)/status/([0-9]{12,20})/?", parsed.path)
        if match and match[1].lower() == handle.lower():
            return match[2], f"https://x.com/{handle}/status/{match[2]}"
    if platform == "facebook" and parsed.hostname in {"www.facebook.com", "m.facebook.com", "facebook.com"}:
        match = re.fullmatch(r"/([^/]+)/(posts|videos)/(?:[^/]+/)?([A-Za-z0-9]+)/?", parsed.path)
        if match and match[1].lower() == handle.lower():
            return match[3], f"https://www.facebook.com{parsed.path.rstrip('/')}/"
    return None


def indexed_public_posts(platform: str, handle: str, known: dict[str, str]) -> PublicPosts:
    domain = "x.com" if platform == "x" else "facebook.com"
    query = f"site:{domain}/{handle}" + ("/status/" if platform == "x" else "/")
    index_url = "https://news.google.com/rss/search?" + urlencode({"q": query, "hl": "en-US", "gl": "US", "ceid": "US:en"})
    root = ET.fromstring(fetch_bytes(index_url, accept="application/rss+xml,application/xml", timeout=12))
    channel = root.find("channel")
    if channel is None:
        raise FetchError("公开搜索索引未返回 RSS 列表。")
    candidates = {}
    publisher_hosts = {"x.com", "www.x.com", "twitter.com", "www.twitter.com"} if platform == "x" else {"facebook.com", "www.facebook.com", "m.facebook.com"}
    for item in channel.findall("item"):
        source = item.find("source")
        if source is None or urlparse(source.get("url", "")).hostname not in publisher_hosts:
            continue
        link = item.findtext("link") or ""
        if not re.fullmatch(r"https://news\.google\.com/rss/articles/[A-Za-z0-9_-]+(?:\?[^#\s]*)?", link):
            continue
        date = parsedate_to_datetime(item.findtext("pubDate") or "").astimezone(timezone.utc)
        title = clean_text(item.findtext("title")).removesuffix(" - Facebook").removesuffix(" - X")
        if title:
            candidates[link] = (date, title)
    links = sorted(candidates, key=lambda link: candidates[link][0], reverse=True)[:INDEX_LIMIT]
    coverage = f"范围：Google 新闻公开索引最近 {len(links)} 条候选结果。"
    if not links:
        return PublicPosts([], coverage)
    targets = dict(known)
    missing = [link for link in links if not _post_identity(platform, handle, known.get(link, ""))]
    if missing:
        targets.update(_index_destinations(missing))
    posts = {}
    unresolved = 0
    for link in links:
        target = targets.get(link, "")
        parsed = urlparse(target)
        if parsed.hostname not in publisher_hosts or parsed.path.startswith(("/login", "/checkpoint", "/i/flow/")):
            unresolved += 1
            continue
        identity = _post_identity(platform, handle, target)
        if not identity:
            continue
        post_id, url = identity
        date, title = candidates[link]
        if platform == "x":
            date = datetime.fromtimestamp(((int(post_id) >> 22) + 1288834974657) / 1000, timezone.utc)
        posts[post_id] = CreatorPost(
            platform=platform, external_id=post_id, url=url, author=handle, author_handle=handle,
            author_url=f"https://{domain}/{handle}", title=title[:200], body=title, occurred_at=date.isoformat(),
            raw={"provider": "google_news_social", "source_url": link,
                 "date_source": "x_post_id" if platform == "x" else "index_pub_date"},
        )
    if unresolved == len(links):
        raise FetchError("公开索引已返回结果，但本次无法核对原帖链接。")
    return PublicPosts(posts.values(), coverage, unresolved)
