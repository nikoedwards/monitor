"""Recover original post images for existing and newly collected official posts."""
from __future__ import annotations

from functools import lru_cache
import re
from threading import BoundedSemaphore
from urllib.parse import urlsplit

from .fetchers import FetchError, fetch_json, fetch_text
from .media_cache import cache_social_cover
from .util import PageMetadataParser

_FETCH_SLOTS = BoundedSemaphore(3)
_POST_PATHS = {
    "x": ({"x.com", "twitter.com"}, r"/([\w]{1,15})/status/([0-9]{12,20})"),
    "facebook": ({"facebook.com"}, r"/([\w.]+)/(?:(?:posts|videos)/(?:[^/]+/)?[\w-]+)"),
    "linkedin": ({"linkedin.com"}, r"/(?:posts/[\w%-]+|feed/update/urn:li:(?:share|ugcPost|activity):\d+)"),
}


def post_image_url(platform, url):
    if not isinstance(url, str):
        return ""
    parsed = urlsplit(url)
    host = parsed.hostname or ""
    if parsed.scheme != "https" or parsed.username or parsed.password:
        return ""
    if platform == "facebook" and host.endswith(".fbcdn.net") and "/rsrc.php/" not in parsed.path:
        return url
    if platform == "linkedin" and host == "media.licdn.com" and not any(
        word in parsed.path for word in ("company-logo", "profile-display", "shrink_100_100")
    ):
        return url
    if platform == "x" and host == "pbs.twimg.com" and parsed.path.startswith(
        ("/media/", "/ext_tw_video_thumb/", "/amplify_video_thumb/", "/tweet_video_thumb/")
    ):
        return url
    return ""


def _post_path(platform, url):
    parsed = urlsplit(url)
    hosts, pattern = _POST_PATHS[platform]
    if parsed.scheme != "https" or parsed.netloc.lower().removeprefix("www.") not in hosts:
        return None
    return re.fullmatch(pattern, parsed.path.rstrip("/"))


def _original_image(platform, url):
    post = _post_path(platform, url)
    if not post:
        return ""
    if platform == "x":
        data = fetch_json(f"https://api.fxtwitter.com/{post[1]}/status/{post[2]}", timeout=8)
        tweet = data.get("tweet") or {}
        if str(tweet.get("id")) != post[2] or (tweet.get("author") or {}).get("screen_name", "").lower() != post[1].lower():
            return ""
        for media in (tweet.get("media") or {}).get("all", []):
            candidate = post_image_url(platform, media.get("thumbnail_url") or media.get("url"))
            if candidate:
                return candidate
        return ""
    page = PageMetadataParser()
    page.feed(fetch_text(url, timeout=10))
    canonical = _post_path(platform, page.meta.get("og:url", ""))
    if not canonical:
        return ""
    if platform == "facebook" and canonical[1].lower() != post[1].lower():
        return ""
    if platform == "linkedin" and canonical[0].lower() != post[0].lower():
        return ""
    return post_image_url(platform, page.meta.get("og:image"))


@lru_cache(maxsize=512)
def recover_cover(platform, url, stored, retry_window):
    """Cache failed lookups for one short window. The image itself lives on disk."""
    with _FETCH_SLOTS:
        try:
            candidate = post_image_url(platform, stored)
            if candidate:
                try:
                    return cache_social_cover(url, candidate)
                except FetchError:
                    pass  # A signed media URL may have expired. Read the current post.
            fresh = _original_image(platform, url)
            if fresh and fresh != candidate:
                return cache_social_cover(url, fresh)
        except (FetchError, OSError, ValueError, TypeError, AttributeError):
            pass
    return ""
