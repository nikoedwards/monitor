"""Read identity and authored posts from LinkedIn's public page evidence."""
from __future__ import annotations

import json
import re
from urllib.parse import unquote, urljoin, urlsplit

from bs4 import BeautifulSoup

from ...util import clean_text
from .base import ActivityRef, ProfileSnapshot, RenderResult


def linkedin_path(url: str) -> str:
    try:
        parsed = urlsplit(url or "")
        host = parsed.hostname or ""
        if parsed.scheme in ("http", "https") and (host == "linkedin.com" or host.endswith(".linkedin.com")):
            return unquote(parsed.path).rstrip("/")
    except ValueError:
        pass
    return ""


def profile_key(url: str) -> str:
    match = re.fullmatch(r"/in/([^/]+)", linkedin_path(url), re.I)
    return match[1].casefold() if match else ""


def post_source(url: str) -> tuple[str, str]:
    path = linkedin_path(url)
    match = re.fullmatch(r"/feed/update/urn:li:(activity|share|ugcPost):(\d+)", path)
    if match:
        return f"{match[1]}:{match[2]}", "https://www.linkedin.com" + path
    match = re.fullmatch(r"/posts/[^/]+[_-]activity-(\d+)(?:-[\w-]+)?", path)
    if match:
        return f"activity:{match[1]}", "https://www.linkedin.com" + path
    return "", ""


def page_chrome(text: str) -> bool:
    value = clean_text(text).casefold().replace("’", "'")
    return value.startswith(("by clicking agree & join", "by clicking continue to join or sign in")) or value in {
        "password (6+ characters)", "linkedin is better on the app", "your california privacy choices",
        "don't have the app? get it in the microsoft store.", "bahasa indonesia (indonesian)",
        "简体中文 (chinese (simplified))", "正體中文 (chinese (traditional))", "sign up",
    }


def login_identity(value: str) -> bool:
    return bool(re.search(r"^(?:sign up|sign in|log in|join linkedin|linkedin login)(?:\s*[|,:].*)?$"
                          r"|750 million\+ members|manage your professional identity",
                          clean_text(value), re.I))


def _text(node, selector: str) -> str:
    match = node.select_one(selector)
    return clean_text(match.get_text(" ", strip=True)) if match else ""


def _person_data(soup, url: str) -> dict:
    unlinked = []
    for script in soup.select('script[type="application/ld+json"]'):
        try:
            data = json.loads(script.string or "")
        except (TypeError, ValueError):
            continue
        nodes = list(data) if isinstance(data, list) else [data]
        for node in nodes:
            if not isinstance(node, dict):
                continue
            graph = node.get("@graph")
            if isinstance(graph, list):
                nodes.extend(graph)
            entity = node.get("mainEntity")
            if isinstance(entity, dict):
                nodes.append(entity)
            if node.get("@type") != "Person":
                continue
            link = node.get("url") or node.get("@id")
            if not link:
                unlinked.append(node)
            elif isinstance(link, str) and profile_key(urljoin(url, link)) == profile_key(url):
                return node
    return unlinked[0] if len(unlinked) == 1 else {}


def _first_string(value) -> str:
    if isinstance(value, list):
        value = value[0] if value else ""
    return clean_text(value) if isinstance(value, str) else ""


def read_identity(page: RenderResult, url: str) -> ProfileSnapshot:
    soup = BeautifulSoup(page.html or "", "html.parser")
    person = _person_data(soup, url)
    name = _first_string(person.get("name")) or _text(soup, "h1.top-card-layout__title, main h1")
    title = _first_string(person.get("jobTitle"))
    employer = person.get("worksFor")
    if isinstance(employer, list):
        employer = next((item for item in employer if item), {})
    company = _first_string(employer.get("name") if isinstance(employer, dict) else employer)
    for job in soup.select(".experience-item"):
        dates = _text(job, ".date-range")
        if re.search(r"\b(present|current)\b|至今", dates, re.I):
            title = title or _text(job, ".profile-section-card__title")
            company = company or _text(job, ".profile-section-card__subtitle a[href*='/company/']")
            break
    headline = _text(soup, ".top-card-layout__headline, .text-body-medium.break-words")
    raw_title = clean_text(page.meta.get("og:title") or page.title)
    parts = re.sub(r"\s*\|\s*LinkedIn\s*$", "", raw_title, flags=re.I).split(" - ", 1)
    name = name or parts[0]
    if len(parts) == 2:
        headline = headline or parts[1]
    employment = re.fullmatch(r"(.+?)\s+(?:at|@)\s+(.+)", headline, re.I)
    if employment:
        title, company = title or employment[1], company or employment[2]
    elif not title and re.search(r"\b(engineer|director|manager|president|VP|CEO|CTO|founder|head|lead|designer|scientist)\b|总监|经理|工程师", headline, re.I):
        title = headline
    company = company or _text(soup, ".topcard__flavor a[href*='/company/']")
    if not name or name.casefold() in {"linkedin", "linkedin.com", "www.linkedin.com", "profile not found"} or login_identity(name):
        return ProfileSnapshot(status="blocked", error="未能从 LinkedIn 个人页确认身份。")
    return ProfileSnapshot(name=name, title=title, company=company, headline=headline, is_active=True,
                           status="ok" if title and company else "partial",
                           raw={"final_url": page.final_url or url, "method": page.method})


def authored_posts(html: str, url: str) -> list[ActivityRef]:
    soup = BeautifulSoup(html or "", "html.parser")
    cards = "article, .feed-shared-update-v2, .main-feed-activity-card, .base-main-feed-card"
    actor = ".update-components-actor__meta-link[href], .update-components-actor__image[href], .base-main-feed-card__actor-link[href]"
    body = ".update-components-text, .feed-shared-update-v2__description, .main-feed-activity-card__commentary"
    posts = []
    for card in soup.select(cards):
        # Quoted and recommended posts can contain another person's byline.
        for nested in card.select(cards):
            nested.extract()
        author = card.select_one(actor)
        if not author or profile_key(urljoin(url, author["href"])) != profile_key(url):
            continue
        text = _text(card, body)
        if not text or page_chrome(text):
            continue
        source = ""
        urn = card.get("data-urn") or card.get("data-activity-urn") or card.get("data-id") or ""
        if re.fullmatch(r"urn:li:(activity|share|ugcPost):\d+", urn):
            source = f"https://www.linkedin.com/feed/update/{urn}"
        else:
            for anchor in card.select("a.main-feed-card__overlay[href], a.base-card__full-link[href], "
                                      "a.update-components-actor__sub-description-link[href], "
                                      "a[data-tracking-control-name*='timestamp'][href]"):
                _, source = post_source(urljoin(url, anchor["href"]))
                if source:
                    break
        if source:
            timestamp = card.select_one("time[datetime]")
            posts.append(ActivityRef(text=text, url=source, posted_at=timestamp["datetime"] if timestamp else ""))
        if len(posts) >= 20:
            break
    return posts
