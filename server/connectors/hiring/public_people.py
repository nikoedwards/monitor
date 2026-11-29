"""Discover public profile evidence without credentials. Treat search hits as leads."""
import re
from datetime import datetime, timedelta, timezone
from email.utils import parsedate_to_datetime
from urllib.parse import urlencode, urlsplit
from xml.etree import ElementTree as ET

from bs4 import BeautifulSoup

from ...fetchers import FetchError, fetch_bytes, fetch_page
from ...util import clean_text
from ..social_discovery import _index_destinations
from .base import ActivityRef, ProfileSnapshot
from .people_evidence import login_identity, page_chrome, post_source, profile_key


def _date(value):
    try:
        try:
            result = datetime.fromisoformat(value.replace("Z", "+00:00"))
        except ValueError:
            result = parsedate_to_datetime(value)
        return result.astimezone(timezone.utc) if result.tzinfo else None
    except (AttributeError, TypeError, ValueError, OverflowError):
        return None


def _hits(query, limit, known):
    url = "https://news.google.com/rss/search?" + urlencode({"q": query, "hl": "en-US", "gl": "US", "ceid": "US:en"})
    root = ET.fromstring(fetch_bytes(url, accept="application/rss+xml", timeout=9, max_bytes=600_000))
    hits = {}
    for item in root.findall("./channel/item"):
        link = item.findtext("link") or ""
        publisher = item.find("source")
        if publisher is None or urlsplit(publisher.get("url", "")).hostname not in {"linkedin.com", "www.linkedin.com"}:
            continue
        if not re.fullmatch(r"https://news\.google\.com/rss/articles/[\w-]+(?:\?[^#\s]*)?", link):
            continue
        hits[link] = (clean_text(item.findtext("title")).removesuffix(" - LinkedIn"), item.findtext("pubDate"))
        if len(hits) == limit:
            break
    links = {link: known[link] for link in hits if link in known}
    missing = [link for link in hits if link not in links]
    if missing:
        try:
            links.update(_index_destinations(missing))
        except FetchError:
            if not links:
                raise
    return [(title, date, links[link], link) for link, (title, date) in hits.items() if link in links]


def _company_article(site, name, company, role):
    """Verify a dated role attribution in the monitored company's own news feed."""
    site = urlsplit(site or "")
    if site.scheme != "https" or not site.hostname:
        return None
    origin = "https://" + site.netloc
    try:
        root = ET.fromstring(fetch_bytes(origin + "/blogs/news.atom", accept="application/atom+xml",
                                         timeout=8, max_bytes=1_500_000))
    except (FetchError, ET.ParseError):
        return None
    # Keep compound roles intact even when the publisher swaps their order.
    roles = [re.escape(part.strip()) for part in re.split(r"\s+(?:and|&)\s+", role, flags=re.I)]
    combined = r"\s+(?:and|&)\s+".join(roles)
    reverse = r"\s+(?:and|&)\s+".join(reversed(roles))
    title = rf"(?:{combined}|{reverse})"
    n, c = re.escape(name), re.escape(company)
    attribution = re.compile(rf"\b(?:{c}(?:['’]s)?\s+{title}\s*,?\s+{n}|{n},\s*{title}\s+(?:of|at)\s+{c})\b", re.I)
    now = datetime.now(timezone.utc)
    for entry in root.findall("{*}entry"):
        date = _date(entry.findtext("{*}published"))
        if not date or not now - timedelta(days=180) <= date <= now:
            continue
        text = BeautifulSoup(entry.findtext("{*}content") or "", "html.parser").get_text(" ", strip=True)
        link = next((x.get("href", "") for x in entry.findall("{*}link") if x.get("rel") == "alternate"), "")
        target = urlsplit(link)
        if target.scheme == "https" and target.hostname == site.hostname and attribution.search(text):
            return link, date.isoformat()
    return None


def _identity(profile, brand, known):
    key = profile_key(profile["profile_url"])
    if not key or not re.fullmatch(r"[\w%-]+", key):
        return None
    for title, stamp, target, index in _hits("site:linkedin.com/in/" + key, 3, known):
        if profile_key(target) != key:
            continue
        match = re.fullmatch(r"(.{2,100}?)\s+[-–—]\s+(.{2,140}?)\s+(?:at|@)\s+(.{1,120})", title, re.I)
        if not match or login_identity(match[1]):
            continue
        name, role, company = map(clean_text, match.groups())
        article = None
        if company.casefold() == (brand.get("name") or "").casefold():
            article = _company_article(brand.get("official_website"), name, company, role)
        date = _date(stamp)
        now = datetime.now(timezone.utc)
        if not article and not (date and now - timedelta(days=30) <= date <= now):
            continue
        return ProfileSnapshot(name=name, title=role, company=company, headline=f"{role} at {company}",
                               raw={"provider": "public_index", "source_url": article[0] if article else target,
                                    "evidence_date": article[1] if article else date.isoformat(),
                                    "profile_index": index, "profile_url": target})
    return None


def _post(url, key):
    ext, source = post_source(url)
    if not ext or not urlsplit(source).path.casefold().startswith("/posts/" + key + "_"):
        return None
    page = fetch_page(source, timeout=9)
    if post_source(page.get("final_url", ""))[0] != ext:
        return None
    for doc in page.get("json_ld", []):
        if not isinstance(doc, dict):
            continue
        for node in doc.get("@graph", [doc]):
            if not isinstance(node, dict) or node.get("@type") != "SocialMediaPosting":
                continue
            author = node.get("author")
            if not isinstance(author, dict) or profile_key(author.get("url") or "") != key:
                continue
            text = clean_text(node.get("articleBody") or node.get("headline"))
            date = _date(node.get("datePublished"))
            if text and not page_chrome(text) and date:
                return ActivityRef(text=text[:320], url=source, posted_at=date.isoformat(),
                                   raw={"provider": "public_post", "author_url": author["url"]})
    return None


def public_capture(profile, brand, identity=None, *, known=None, need_posts=True):
    key = profile_key(profile["profile_url"])
    if not key:
        return None, []
    known = known or {}
    if identity is None or not (identity.company and identity.title):
        try:
            candidate = _identity(profile, brand, known)
            if candidate and identity:
                # A current profile takes precedence over an older indexed title.
                for field in ("name", "title", "company"):
                    current = getattr(identity, field)
                    if current and current.casefold() != getattr(candidate, field).casefold():
                        candidate = None
                        break
            if candidate:
                identity = candidate
        except (FetchError, ET.ParseError, ValueError):
            pass
    if not identity or not identity.name:
        return None, []
    if not need_posts:
        return identity, []
    search_name = identity.name.replace('"', " ")
    query = f'site:linkedin.com/posts "{search_name}" {identity.company or brand.get("name", "")}'
    posts = []
    try:
        hits = _hits(query, 6, known)
        for _, _, url, index in hits:
            try:
                post = _post(url, key)
            except (FetchError, ValueError):
                continue
            if post:
                post.raw["post_index"] = index
                posts.append(post)
    except (FetchError, ET.ParseError, ValueError):
        pass
    if not posts:
        identity.status = "partial"
        identity.error = "已核实人员资料，本次公开索引未取得可核实的本人帖子。"
    return identity, posts
