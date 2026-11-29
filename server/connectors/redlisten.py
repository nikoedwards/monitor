"""Read the documented, keyless Redlisten previews. Each page is a bounded sample."""
import re
from datetime import datetime, timedelta, timezone
from urllib.parse import quote

from ..fetchers import FetchError, fetch_json


def preview_listing(query: str, subreddit: str = "") -> dict:
    if subreddit:
        if not re.fullmatch(r"[A-Za-z0-9_]+", subreddit):
            raise ValueError("无法解析 subreddit 名称")
        name = subreddit.lower()
        page = f"https://redlisten.com/r/{name}"
        field = "newest_posts"
    else:
        name = "-".join(query.lower().split())
        page = "https://redlisten.com/reddit/" + quote(name, safe="")
        field = "sample_posts"
    data = fetch_json(page + "?format=json", timeout=20)
    if not isinstance(data, dict) or not isinstance(data.get(field), list):
        raise FetchError("Redlisten 预览尚未就绪或缺少帖子列表")
    expected = str(data.get("subreddit") or "").lower() if subreddit else str(data.get("keyword") or "").lower()
    if (subreddit and expected != f"r/{name}") or (not subreddit and "-".join(expected.split()) != name):
        raise FetchError("Redlisten 预览与请求的来源不符")
    try:
        updated = datetime.fromisoformat(str(data["updated"]).replace("Z", "+00:00"))
        age = datetime.now(timezone.utc) - updated
    except (KeyError, TypeError, ValueError) as exc:
        raise FetchError("Redlisten 预览缺少有效更新时间") from exc
    if not -timedelta(minutes=10) <= age <= timedelta(days=1):
        raise FetchError(f"Redlisten 预览时间异常或已超过 24 小时：{updated.isoformat()}")

    children = []
    for post in data[field][:10]:
        if not isinstance(post, dict):
            continue
        url = str(post.get("url") or "")
        match = re.fullmatch(r"https://(?:www\.)?reddit\.com/r/([A-Za-z0-9_]+)/comments/[a-z0-9]+(?:/[^/?#]*)?/?", url, re.I)
        if not match or (subreddit and match[1].lower() != name):
            continue
        stamp = post.get("created_utc")
        if not isinstance(stamp, (float, int)) or not 0 < stamp <= updated.timestamp() + 600:
            continue
        if not isinstance(post.get("title"), str) or not post["title"].strip():
            continue
        children.append({"data": {
            "title": post["title"], "url": url, "created_utc": stamp, "subreddit": match[1],
            "selftext": post.get("snippet"), "score": post.get("score"), "num_comments": post.get("comments"),
        }})
    if data[field] and not children:
        raise FetchError("Redlisten 预览缺少可验证的原帖链接、标题或发布时间")
    return {"data": {"children": children}, "preview_url": page, "preview_updated_at": updated.isoformat()}
