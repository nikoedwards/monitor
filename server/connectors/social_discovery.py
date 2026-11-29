"""Discover posts exposed on public company pages and in the Google News RSS index."""
from __future__ import annotations

import asyncio
import json
import re
from datetime import datetime, timezone
from email.utils import parsedate_to_datetime
from urllib.parse import urlencode, urlparse
from xml.etree import ElementTree as ET

from ..fetchers import FetchError, fetch_bytes, fetch_text
from ..browser_jobs import chromium_args, run_browser_job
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
            posts[activity[1]] = CreatorPost(
                platform="linkedin", external_id=f"urn:li:activity:{activity[1]}", url=url,
                author=author.get("name") or handle, author_handle=handle, author_url=company_url,
                title=text[:200], body=text, occurred_at=date.astimezone(timezone.utc).isoformat(),
                raw={"provider": "linkedin_public_company", "source_url": company_url},
            )
    if verify_domain and not matched_domain:
        raise FetchError("原 LinkedIn 公司链接失效，候选页面未能与品牌官网核对。")
    if not posts:
        raise FetchError("LinkedIn 公司公开页未提供可核对作者和发布时间的动态。")
    return PublicPosts(posts.values(), "范围：公司公开主页展示的动态。")


async def _index_destinations(links: list[str], constrained: bool) -> list[str]:
    # Use the ordinary reader navigation to the publisher. Stop at the
    # outgoing request; only the index page needs to load in this browser.
    from playwright.async_api import Error, async_playwright
    from ..snapshot_cdp import _browser_binary

    async with async_playwright() as pw:
        browser = await pw.chromium.launch(executable_path=_browser_binary(), headless=True, args=chromium_args(constrained))
        context = await browser.new_context(service_workers="block")

        async def resolve(url):
            page = await context.new_page()
            destination = asyncio.get_running_loop().create_future()

            async def route_request(route):
                request = route.request
                parsed = urlparse(request.url)
                if parsed.scheme == "https" and parsed.hostname == "news.google.com":
                    await route.continue_()
                elif request.is_navigation_request() and request.frame == page.main_frame:
                    if not destination.done():
                        destination.set_result(request.url)
                    await route.abort()
                elif parsed.scheme == "https" and (parsed.hostname or "").endswith(".gstatic.com"):
                    await route.continue_()
                else:
                    await route.abort()

            try:
                await page.route("**/*", route_request)
                try:
                    await page.goto(url, wait_until="commit", timeout=10000)
                except Error:
                    if not destination.done():
                        return ""
                return await asyncio.wait_for(destination, timeout=12)
            except (Error, asyncio.TimeoutError):
                return ""
            finally:
                await page.close()

        try:
            if constrained:
                return [await resolve(link) for link in links]
            return await asyncio.gather(*(resolve(link) for link in links))
        finally:
            await browser.close()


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
        result = run_browser_job("social_index", {"links": missing})
        targets.update(zip(missing, result["destinations"]))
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
