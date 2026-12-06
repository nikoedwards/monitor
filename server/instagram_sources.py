"""Look for attributed Instagram embeds on the regional publisher sites."""
import re
from datetime import datetime
from html.parser import HTMLParser
from urllib.parse import urlsplit
from xml.etree import ElementTree as ET

from .connectors.creators.base import CreatorPost
from .connectors.public_social import _instagram_shortcode_id
from .fetchers import FetchError, fetch_text

SOURCES = {
    "plaud_hk": ("https://hk.plaud.ai/", "https://hk.plaud.ai/blogs/news.atom",
                 "https://vastworld.com.hk/en/blogs/news.atom"),
    "plaud_sg": ("https://sea.plaud.ai/", "https://sea.plaud.ai/blogs/news.atom"),
    "plaud_fr": ("https://fr.plaud.ai/", "https://fr.plaud.ai/blogs/news.atom"),
}


def permalink(value):
    match = re.fullmatch(
        r"https://(?:www\.)?instagram\.com/(?:(?P<author>[a-z0-9._]+)/)?"
        r"(?P<kind>p|reel|tv)/(?P<code>[A-Za-z0-9_-]{1,32})/?(?:[?#][^\s]*)?",
        value or "", re.I)
    if match:
        return f"https://www.instagram.com/{match['kind'].lower()}/{match['code']}/", (match['author'] or '').lower()
    return "", ""


class Embeds(HTMLParser):
    def __init__(self, handle, source):
        super().__init__()
        self.handle = handle
        self.source = source
        self.links = set()
        self.posts = {}
        self.block = None
        self.depth = 0

    def handle_starttag(self, tag, attributes):
        attrs = dict(attributes)
        url, owner = permalink(attrs.get("data-instgrm-permalink") or attrs.get("href"))
        if url:
            self.links.add(url)
        if tag == "blockquote":
            self.depth += 1
            if self.depth == 1 and url and "instagram-media" in (attrs.get("class") or "").split():
                self.block = {"url": url, "owners": {owner} if owner else set(), "times": [], "anchor": None}
        elif self.block is not None and tag == "a":
            self.block["anchor"] = [] if url == self.block["url"] else None
        elif self.block is not None and tag == "time" and attrs.get("datetime"):
            self.block["times"].append(attrs["datetime"])

    def handle_data(self, data):
        if self.block is not None and self.block["anchor"] is not None:
            self.block["anchor"].append(data)

    def handle_endtag(self, tag):
        if tag == "a" and self.block is not None and self.block["anchor"] is not None:
            label = " ".join(" ".join(self.block["anchor"]).split())
            author = re.fullmatch(r"(?:A post shared by|Une publication partagée par)\s+[^@()]{0,120}\(@([\w.]+)\)", label, re.I)
            if author:
                self.block["owners"].add(author[1].lower())
            self.block["anchor"] = None
        if tag != "blockquote" or not self.depth:
            return
        self.depth -= 1
        if self.depth or self.block is None:
            return
        block, self.block = self.block, None
        if block["owners"] != {self.handle} or len(set(block["times"])) != 1:
            return
        try:
            published = datetime.fromisoformat(block["times"][0].replace("Z", "+00:00"))
        except ValueError:
            return
        if published.tzinfo is None:
            return
        url = block["url"]
        code = url.rstrip("/").split("/")[-1]
        self.posts[url] = CreatorPost(
            platform="instagram", external_id=_instagram_shortcode_id(code) or code,
            author=self.handle, author_handle=self.handle, author_url=f"https://www.instagram.com/{self.handle}/",
            url=url, occurred_at=published.isoformat(), title=f"Instagram · @{self.handle}",
            raw={"provider": "publisher_instagram_embed", "evidence_url": self.source},
        )


def scan_sources(handle, limit):
    posts, candidates, checked, errors = {}, set(), [], []
    for source in SOURCES[handle]:
        try:
            document = fetch_text(source, accept="application/atom+xml,text/html,*/*", timeout=12)
            fragments = [(source, document)]
            if source.endswith(".atom"):
                feed = ET.fromstring(document)
                if feed.tag != "{http://www.w3.org/2005/Atom}feed":
                    raise ValueError("订阅格式异常")
                fragments = []
                for entry in feed.findall("{*}entry")[:40]:
                    link = entry.find("{*}link[@rel='alternate']")
                    href = link.get("href", "") if link is not None else ""
                    evidence_url = href if urlsplit(href).netloc == urlsplit(source).netloc else source
                    fragments.append((evidence_url, entry.findtext("{*}content") or entry.findtext("{*}summary") or ""))
            elif "<html" not in document.lower():
                raise ValueError("主页格式异常")
            for evidence, content in fragments:
                parser = Embeds(handle, evidence)
                parser.feed(content)
                parser.close()
                posts.update(parser.posts)
                candidates.update(parser.links)
            checked.append(source)
        except (FetchError, ET.ParseError, ValueError) as exc:
            errors.append(f"{source} ({str(exc)[:65]})")
    proven = sorted(posts.values(), key=lambda p: datetime.fromisoformat(p.occurred_at), reverse=True)
    report = f"已查 {'、'.join(checked) or '0 个来源'}。原帖链接 {len(candidates)} 个，作者和发布时间均可核实 {len(posts)} 条。"
    if errors:
        report += "读取失败：" + "、".join(errors) + "。"
    if candidates - posts.keys():
        report += "待核实：" + sorted(candidates - posts.keys())[0]
    if not checked:
        raise FetchError(report)
    return proven[:limit], report
