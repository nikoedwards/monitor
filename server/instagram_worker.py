"""Exchange a bounded batch of public Instagram results with the isolated worker.

Only the manifest and conditional import touch production SQLite. Collection
runs separately and receives no production database or access code.
"""
import json
import re
import sys
from dataclasses import asdict
from datetime import datetime, timezone

from .instagram_accounts import profile_handle
from .instagram_sources import SOURCES as PUBLISHERS, scan_sources

MAX_ACCOUNTS = 12
MAX_POSTS = 12
MAX_INPUT = 8_000_000
REGIONAL_URLS = tuple(f"https://www.instagram.com/{handle}" for handle in PUBLISHERS)
PENDING = f"""(last_status = 'worker_pending' OR
    (last_status='blocked' AND lower(rtrim(url, '/')) IN ({','.join('?' for _ in REGIONAL_URLS)})) OR
    (last_status = 'error' AND (last_error LIKE 'Browser collector deferred:%'
    OR last_error LIKE 'Browser collector cooling down%'
    OR last_error LIKE 'Browser collector stopped:%')))"""


def manifest(conn):
    rows = conn.execute(f"""
        SELECT id, brand_id, url, last_collect_at, last_status FROM links
        WHERE dimension='marketing' AND channel='social' AND platform='instagram'
          AND status='active' AND {PENDING}
        ORDER BY last_collect_at, id LIMIT ?
    """, (*REGIONAL_URLS, MAX_ACCOUNTS))
    return [dict(row, publisher_only=profile_handle(row["url"]) in PUBLISHERS)
            for row in rows if profile_handle(row["url"])]


def capture(items):
    from .connectors.public_social import collect_instagram_public
    from .fetchers import FetchError

    if not isinstance(items, list) or len(items) > MAX_ACCOUNTS:
        raise ValueError("Invalid account batch")
    results = []
    for item in items:
        handle = profile_handle(item["url"])
        if not handle:
            raise ValueError("Invalid account URL")
        try:
            if handle in PUBLISHERS:
                posts, report = scan_sources(handle, MAX_POSTS)
                results.append({"account": item, "source_report": report, "posts": [asdict(post) for post in posts]})
                continue
            posts = collect_instagram_public(f"https://www.instagram.com/{handle}/", handle, limit=MAX_POSTS)
            if any(post.author_handle.lower().lstrip("@") != handle for post in posts):
                raise FetchError("Instagram 返回的作者与配置账号不一致。")
            results.append({"account": item, "posts": [asdict(post) for post in posts]})
        except FetchError as exc:
            results.append({"account": item, "error": str(exc)[:500]})
    return results


def apply_result(conn, result):
    from .connectors.base import _update_brand_run, _update_source_stats
    from .connectors.creators.base import CreatorPost
    from .connectors.social import (
        SOURCE_ID, _error_status, _payload, _refresh_existing_social_records,
        _touch_link, social_account_status,
    )
    from .records import insert_record_if_new
    from .util import utc_now

    account = result["account"]
    row = conn.execute(f"""
        SELECT * FROM links WHERE id=? AND brand_id=? AND url=? AND status='active'
        AND platform='instagram' AND channel='social' AND dimension='marketing' AND {PENDING}
        AND last_collect_at IS ? AND last_status=?
    """, (account["id"], account["brand_id"], account["url"], *REGIONAL_URLS, account["last_collect_at"],
          account["last_status"])).fetchone()
    if not row:
        return {"status": "superseded", "created": 0}

    link = dict(row)
    brand_id = link["brand_id"]
    handle = profile_handle(link["url"])
    posts = result.get("posts", [])
    if not isinstance(posts, list) or len(posts) > MAX_POSTS or not handle:
        raise ValueError("Invalid post batch")
    count = 0
    if result.get("error"):
        status, message = _error_status(RuntimeError(str(result["error"])[:500]))
    else:
        payloads = []
        for item in posts:
            post = CreatorPost(**item)
            if (post.platform != "instagram" or post.author_handle.lower().lstrip("@") != handle
                    or not post.external_id or not re.fullmatch(r"https://www\.instagram\.com/(p|reel|tv)/[\w-]+/?", post.url)):
                raise ValueError("Post does not match the monitored account")
            post.raw.update(collected_at=utc_now(), collection_worker="external")
            payloads.append(_payload({"id": brand_id}, link, post))
        for payload in _refresh_existing_social_records(conn, payloads):
            count += int(insert_record_if_new(conn, payload) is not None)
        status = "ok" if posts else "empty"
        message = f"独立工作机读取 {len(posts)} 条公开帖子，新增 {count} 条。"
        if result.get("source_report") and handle in PUBLISHERS:
            status = "ok" if posts else "awaiting_source"
            message = str(result["source_report"]) + f" 新增 {count} 条。下次按每日调度复查。"
    _touch_link(conn, link["id"], status, message)
    state = social_account_status(conn, brand_id)
    _update_brand_run(conn, SOURCE_ID, brand_id, status=state["status"], error=state["error"], added=count)
    _update_source_stats(conn, SOURCE_ID, status=state["status"], error=state["error"], added=count)
    return {"status": status, "created": count}


def import_verified(conn, items):
    """Backfill operator-verified permalinks without changing the automatic collection clock."""
    from .connectors.creators.base import CreatorPost
    from .connectors.public_social import _instagram_shortcode_id
    from .connectors.social import _payload
    from .records import insert_record_if_new
    from .util import utc_now

    links = {profile_handle(row["url"]): dict(row) for row in conn.execute("""
        SELECT l.* FROM links l JOIN brands b ON b.id=l.brand_id
        WHERE lower(b.slug)='plaud' AND l.dimension='marketing' AND l.channel='social'
        AND l.platform='instagram' AND l.status='active'
    """)}
    rows = []
    for item in items:
        url = item["url"]
        match = re.fullmatch(r"https://www\.instagram\.com/([a-z0-9._]+)/(p|reel|tv)/([A-Za-z0-9_-]{1,32})/", url)
        if not match or match[1] not in PUBLISHERS or match[1] not in links:
            raise ValueError("Expected an active Plaud regional account's author-qualified permalink")
        handle, kind, code = match.groups()
        published = datetime.fromisoformat(item["published_at"].replace("Z", "+00:00"))
        if published.tzinfo is None or published > datetime.now(timezone.utc):
            raise ValueError("Expected the original post timestamp with timezone")
        title = item["title"].strip()
        if not title or len(title) > 300:
            raise ValueError("Expected a short verified title")
        link = links[handle]
        post = CreatorPost(platform="instagram", external_id=_instagram_shortcode_id(code) or code,
                           url=f"https://www.instagram.com/{kind}/{code}/", author=handle,
                           author_handle=handle, author_url=link["url"], title=title, body=title,
                           occurred_at=published.astimezone(timezone.utc).isoformat(),
                           raw={"provider": "verified_instagram_permalink", "evidence_url": url,
                                "verified_at": utc_now()})
        payload = _payload({"id": link["brand_id"]}, link, post)
        payload["region"] = link["region"]
        rows.append((code, payload))
    result = []
    for code, payload in rows:
        inserted = insert_record_if_new(conn, payload)
        result.append({"post": code, "status": "created" if inserted else "existing"})
    return result


def read_batch():
    raw = sys.stdin.buffer.read(MAX_INPUT + 1)
    if len(raw) > MAX_INPUT:
        raise ValueError("Input too large")
    value = json.loads(raw)
    if not isinstance(value, list) or len(value) > MAX_ACCOUNTS:
        raise ValueError("Invalid batch")
    return value


if __name__ == "__main__":
    from .db import db

    mode, = sys.argv[1:]
    if mode == "manifest":
        with db() as conn:
            print(json.dumps(manifest(conn)))
    elif mode == "capture":
        print(json.dumps(capture(read_batch()), ensure_ascii=False))
    elif mode == "apply":
        for result in read_batch():
            with db() as conn:
                conn.execute("BEGIN IMMEDIATE")
                print(json.dumps(apply_result(conn, result)), flush=True)
    elif mode == "import-verified":
        items = read_batch()
        with db() as conn:
            conn.execute("BEGIN IMMEDIATE")
            print(json.dumps(import_verified(conn, items)), flush=True)
    else:
        raise SystemExit("Expected manifest, capture, apply or import-verified")
