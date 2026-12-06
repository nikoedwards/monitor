"""Collect individual user reviews for the brand's monitored sales listings."""
from __future__ import annotations

import hashlib
import json
import re
from datetime import datetime, timedelta, timezone
from urllib.parse import urlencode, urljoin, urlsplit

from bs4 import BeautifulSoup

from ...fetchers import FetchError, fetch_json, fetch_json_post, fetch_page
from ...util import amazon_market, canonical_url, clean_text, extract_asin, host_key, normalize_url
from ..base import CollectionBatch
from . import sellersprite_key
from .base import OTHER_PRODUCT_ID
from .dtc import _is_type, _iter_nodes
from .review_catalog import shopify_products


def _targets(conn, brand_id, channel):
    listings = conn.execute("""
        SELECT s.* FROM sales_listings s
        LEFT JOIN links l ON l.id = s.link_id AND l.brand_id = s.brand_id
        WHERE s.brand_id = ? AND s.channel = ? AND s.monitor = 1 AND s.status = 'active'
          AND (s.link_id IS NULL OR (l.status = 'active' AND l.dimension = 'sales' AND l.channel = s.channel))
        ORDER BY (s.product_id IS NULL), s.id
    """, (brand_id, channel))
    yield from (dict(row) for row in listings)
    # Direct links can be configured before the first listing discovery run.
    # An existing paused listing must remain paused.
    links = conn.execute("""
        SELECT l.id AS link_id, l.product_id, l.url, l.platform FROM links l
        WHERE l.brand_id = ? AND l.channel = ? AND l.dimension = 'sales' AND l.status = 'active'
          AND l.url IS NOT NULL AND l.url != ''
          AND NOT EXISTS (SELECT 1 FROM sales_listings s WHERE s.link_id = l.id)
    """, (brand_id, channel))
    yield from (dict(row) for row in links)


def _text(node, selector):
    child = node.select_one(selector)
    return child.get_text(" ", strip=True) if child else ""


def _date(value):
    value = str(value or "").strip()
    if not value:
        return ""
    if re.fullmatch(r"\d{10}|\d{13}", value):
        return datetime.fromtimestamp(int(value) / (1000 if len(value) == 13 else 1), timezone.utc).isoformat()
    try:
        return datetime.fromisoformat(value.replace(" UTC", "+00:00").replace("Z", "+00:00")).isoformat()
    except ValueError:
        pass
    for fmt in ("%B %d, %Y", "%d %B %Y"):
        try:
            return datetime.strptime(re.sub(r"^.*\bon\s+", "", value), fmt).date().isoformat()
        except ValueError:
            continue
    return ""


def _seller_pages(listing, key):
    asin = listing["asin"]
    market = listing.get("marketplace") or amazon_market(listing["url"])
    if not market:
        raise FetchError("无法识别 Amazon 站点")
    page = 1
    previous = None
    while True:
        reply = fetch_json_post("https://api.sellersprite.com/v1/review",
                                {"marketplace": market, "asin": asin, "page": page, "size": 10},
                                headers={"secret-key": key})
        data = reply.get("data") if isinstance(reply, dict) else None
        if isinstance(data, dict):
            data = next((data[k] for k in ("items", "list", "rows", "reviews", "reviewList") if isinstance(data.get(k), list)), None)
        if not isinstance(data, list) or str(reply.get("code", "OK")).upper() not in ("OK", "0", "200", "SUCCESS"):
            raise FetchError("卖家精灵评论接口未返回列表，请检查权限和额度")
        if data and data == previous:
            raise FetchError("卖家精灵重复返回同一页评论")
        previous = data
        yield [dict(id=r.get("reviewId"), body=r.get("content"), title=r.get("title"), author=r.get("author"),
                    date=r.get("date"), rating=r.get("star"), method="sellersprite") for r in data if isinstance(r, dict)]
        if len(data) < 10:
            return
        page += 1


def _amazon_cards(html, url, *, product_page=False):
    reviews = []
    soup = BeautifulSoup(html, "html.parser")
    for node in soup.select('[data-hook="review"]'):
        rid = re.sub(r"^customer_review(?:_foreign)?-", "", node.get("id", ""))
        reviews.append(dict(id=rid, body=_text(node, '[data-hook="review-body"]'),
                            title=_text(node, '[data-hook="review-title"]'), author=_text(node, ".a-profile-name"),
                            date=_text(node, '[data-hook="review-date"]'),
                            rating=_text(node, '[data-hook="review-star-rating"], [data-hook="cmps-review-star-rating"]'),
                            url=urljoin(url, "/gp/customer-reviews/" + rid) if re.fullmatch(r"R[A-Z0-9]+", rid) else url,
                            method="amazon_product_page" if product_page else "amazon_public"))
    if product_page:
        full_ids = {row["id"] for row in reviews if row["body"]}
        excerpts = {}
        for node in soup.select('#customerReviews [data-csa-c-item-id="cr-product-insights-detail-page_read-more-link"]'):
            link = node.select_one('a[href*="/portal/customer-reviews/srp/-/"]')
            rid = re.fullmatch(r"/portal/customer-reviews/srp/-/(R[A-Z0-9]+)", urlsplit(link["href"]).path) if link else None
            quote = node.find("span", recursive=False)
            if not rid or rid[1] in full_ids or not quote:
                continue
            # The page also contains an AI summary. Accept only a marked
            # verbatim quotation paired with an individual review permalink.
            marks = [item.get_text(strip=True) for item in quote.select('[aria-hidden="true"]') if item.get_text(strip=True)]
            if len(marks) < 2 or marks[0] not in ('"', "“") or marks[-1] not in ('"', "”"):
                continue
            body = quote.get_text("", strip=False).strip().strip('"“”').strip()
            if body and len(body) > len(excerpts.get(rid[1], {}).get("body", "")):
                excerpts[rid[1]] = dict(id=rid[1], body=body, url=urljoin(url, rid[0]),
                                        method="amazon_review_excerpt", text_scope="excerpt")
        reviews.extend(excerpts.values())
    return reviews


def _amazon_pages(listing, key):
    if key:
        try:
            yield from _seller_pages(listing, key)
            return
        except (FetchError, ValueError) as exc:
            product = fetch_page(listing["url"])
            yield _amazon_cards(product["html"], listing["url"], product_page=True)
            raise FetchError(f"卖家精灵未完成采集：{exc}") from exc
    url = listing["url"]
    page_num = 1
    while True:
        reviews_url = urljoin(url, f"/product-reviews/{listing['asin']}/?sortBy=recent&pageNumber={page_num}")
        try:
            page = fetch_page(reviews_url)
            rows = _amazon_cards(page["html"], url)
            if not rows:
                raise FetchError("公开评论列表未返回正文")
        except FetchError as exc:
            if page_num == 1:
                product_page = fetch_page(url)
                yield _amazon_cards(product_page["html"], url, product_page=True)
            raise FetchError(f"{exc}；完整采集需要可用的卖家精灵评论权限") from exc
        yield rows
        soup = BeautifulSoup(page["html"], "html.parser")
        if not soup.select_one("li.a-last:not(.a-disabled) a[href]"):
            return
        page_num += 1


def _judge_cards(soup, url, *, store_feed=False):
    rows = []
    for node in soup.select(".jdgm-rev[data-review-id]"):
        stamp = node.select_one(".jdgm-rev__timestamp")
        rating = node.select_one(".jdgm-rev__rating")
        product_path = node.get("data-product-url")
        if store_feed:
            product_link = node.select_one("a.jdgm-rev__prod-link[href]")
            product_path = product_link.get("href") if product_link else product_path
            if not product_path:
                continue
        product_url = urljoin(url, product_path or url)
        if store_feed and (host_key(product_url) != host_key(url) or not re.fullmatch(r"/products/[^/]+/?", urlsplit(product_url).path)):
            continue
        rows.append(dict(id=node["data-review-id"], body=_text(node, ".jdgm-rev__body"),
                         title=_text(node, ".jdgm-rev__title"), author=_text(node, ".jdgm-rev__author"),
                         date=stamp.get("data-content") if stamp else "", rating=rating.get("data-score") if rating else None,
                         url=product_url if host_key(product_url) == host_key(url) else url,
                         method="judgeme_store" if store_feed else "judgeme"))
    return rows


def _structured_reviews(page):
    reviews = []
    for node in _iter_nodes(page["json_ld"]):
        if _is_type(node, "review"):
            reviews.append(node)
        elif _is_type(node, "product"):
            nested = node.get("review") or []
            reviews.extend(nested if isinstance(nested, list) else [nested])
    rows = []
    for review in reviews:
        if not isinstance(review, dict) or not isinstance(review.get("reviewBody"), str):
            continue
        author = review.get("author")
        rating = review.get("reviewRating")
        rows.append(dict(id=review.get("@id"), body=review["reviewBody"], title=review.get("name"),
                         author=author.get("name") if isinstance(author, dict) else author,
                         date=review.get("datePublished"), rating=rating.get("ratingValue") if isinstance(rating, dict) else None,
                         method="structured_review"))
    return rows


def _widget_pages(shop, product_id, url, page_size=10):
    seen = set()
    page_num = 1
    placements = 0
    while True:
        params = urlencode(dict(shop_domain=shop, platform="shopify", product_id=product_id,
                                page=page_num, per_page=page_size, sort_by="most-recent"))
        reply = fetch_json("https://api.judge.me/reviews/reviews_for_widget?" + params)
        if not isinstance(reply, dict) or not isinstance(reply.get("html"), str):
            raise FetchError("Judge.me 评论接口未返回列表")
        rows = _judge_cards(BeautifulSoup(reply["html"], "html.parser"), url)
        ids = {row["id"] for row in rows}
        total = int(reply["total_count"]) if str(reply.get("total_count", "")).isdigit() else None
        if ids and not ids - seen:
            raise FetchError("Judge.me 重复返回同一批评论")
        if not ids and total is None:
            raise FetchError("Judge.me 未确认商品是否有评论")
        if not ids and total is not None and placements < total:
            raise FetchError("Judge.me 评论分页未返回正文")
        yield rows
        seen.update(ids)
        placements += len(rows)
        if total is not None and placements >= total:
            return
        if not rows or (total is None and len(rows) < page_size):
            return
        page_num += 1


class StorefrontUnavailable(FetchError):
    """The storefront itself is rate-limited or has no review bodies."""


def _dtc_pages(listing):
    try:
        page = fetch_page(listing["url"])
    except FetchError as exc:
        if "429" in str(exc):
            raise StorefrontUnavailable(str(exc)) from exc
        raise
    url = page["final_url"]
    html = page["html"]
    soup = BeautifulSoup(html, "html.parser")
    cards = _judge_cards(soup, url)
    widget = soup.select_one(".jdgm-review-widget[data-id]")
    shop = re.search(r"""Shopify\.shop\s*=\s*["']([\w-]+\.myshopify\.com)["']""", html, re.I)
    if widget and shop:
        try:
            yield from _widget_pages(shop[1], widget["data-id"], url)
            return
        except (FetchError, ValueError):
            yield [dict(row, method="judgeme_embedded") for row in cards]
            raise
    rows = cards or _structured_reviews(page)
    if not rows:
        raise StorefrontUnavailable("页面未提供可读取的评论正文")
    yield rows


def _store_feed_pages(host):
    # The public All Reviews widget publishes product permalinks. The store
    # hostname is sufficient and the widget currently serves 25 cards per page.
    base = f"https://{host}/"
    previous_page = None
    page = 1
    total = None
    while True:
        params = urlencode(dict(shop_domain=host, url=host, platform="shopify", page=page,
                                review_type="product-reviews", per_page=25, sort_by="most-recent"))
        reply = fetch_json("https://api.judge.me/reviews/all_reviews_js_based?" + params)
        if not isinstance(reply, dict) or not isinstance(reply.get("html"), str):
            raise FetchError("Judge.me 店铺评论流返回异常")
        if page == 1 and str(reply.get("number_of_product_reviews")).isdigit():
            total = int(reply["number_of_product_reviews"])
        if total is None or str(reply.get("page")) != str(page):
            raise FetchError("Judge.me 店铺评论流缺少有效分页信息")
        soup = BeautifulSoup(reply["html"], "html.parser")
        cards = soup.select(".jdgm-rev[data-review-id]")
        page_ids = [n["data-review-id"] for n in cards]
        if page_ids and page_ids == previous_page:
            yield set(), [], f"{host}：公开评论流第 {page} 页重复，历史覆盖至前 {page - 1} 页"
            return
        previous_page = page_ids
        ids = set(page_ids)
        yield ids, _judge_cards(soup, base, store_feed=True), ""
        # The published total counts product placements. Syndicated reviews
        # can share an ID across placements, so a unique-ID total is smaller.
        if (page - 1) * 25 + len(cards) >= total:
            return
        if len(cards) < 25:
            raise FetchError(f"Judge.me 店铺评论流第 {page} 页提前结束（共 {total} 条展示）")
        page += 1


def _catalog_widget_reviews(host, brand, pending, records):
    # Catalog identifies the product. Only the review provider supplies text.
    if not brand.get("name") or not any("/products/" in item["url"] for item, _ in pending):
        return pending
    try:
        products = shopify_products(host, brand["name"])
    except (FetchError, ValueError, TypeError) as exc:
        return [(item, f"{reason}；Shopify 商品目录：{exc}") for item, reason in pending]
    remaining = []
    for listing, reason in pending:
        url = listing["url"]
        identity = products.get(canonical_url(url))
        if not identity:
            remaining.append((listing, reason))
            continue
        try:
            for rows in _widget_pages(*identity, url, page_size=25):
                for row in rows:
                    if canonical_url(row["url"]) != canonical_url(url):
                        raise FetchError("评论组件返回了其他商品的网址")
                    record = _record(brand["id"], listing, "dtc", row)
                    if record:
                        records[record["external_id"]] = record
        except (FetchError, ValueError) as exc:
            remaining.append((listing, f"{reason}；商品评论组件：{exc}"))
    return remaining


def _read_store_feed(conn, brand_id, host, listings, records):
    by_url = {canonical_url(item["url"]): item for item in listings}
    root = by_url.pop(f"https://{host}", None)
    # An explicitly configured storefront can cover other store products.
    # Paused or separately configured items must follow their own scope.
    reserved = set()
    if root:
        for row in conn.execute("""
            SELECT url FROM sales_listings WHERE brand_id=? AND channel='dtc'
            UNION SELECT url FROM links WHERE brand_id=? AND channel='dtc'
        """, (brand_id, brand_id)):
            reserved.add(canonical_url(row[0]))
    scope = [(item.get("id"), item.get("link_id"), item.get("product_id"), canonical_url(item["url"])) for item in listings]
    scope_hash = hashlib.sha256(json.dumps([sorted(scope, key=str), sorted(reserved)]).encode()).hexdigest()
    previous = conn.execute("SELECT * FROM sales_review_feed_runs WHERE brand_id=? AND host=? AND scope_hash=?",
                            (brand_id, host, scope_hash)).fetchone()
    now = datetime.now(timezone.utc)
    anchor = set()
    previous_note = ""
    if previous and previous["full_scan_at"] > (now - timedelta(days=7)).isoformat():
        saved = json.loads(previous["anchor_json"])
        anchor = set(saved["ids"] if isinstance(saved, dict) else saved)
        previous_note = saved.get("note", "") if isinstance(saved, dict) else ""
    collected_ids = set()
    new_anchor = set()
    full_scan_at = now.isoformat()
    coverage_note = ""
    for page_num, (ids, rows, note) in enumerate(_store_feed_pages(host), 1):
        if note:
            coverage_note = note
            break
        # A later run reads through the previous second page to allow for
        # pinned reviews. Changed scope or a weekly reconciliation reads all.
        if page_num <= 2:
            new_anchor = ids or new_anchor
        collected_ids.update(ids)
        for row in rows:
            url = canonical_url(row["url"])
            listing = by_url.get(url)
            if listing is None and root and url not in reserved:
                listing = {**root, "url": row["url"], "product_id": None}
            if listing:
                record = _record(brand_id, listing, "dtc", row)
                if record:
                    records[record["external_id"]] = record
        if anchor and anchor <= collected_ids:
            full_scan_at = previous["full_scan_at"]
            coverage_note = previous_note
            break
    matched_urls = {canonical_url(record["url"]) for record in records.values()}
    if previous:
        matched_urls.update(canonical_url(row[0]) for row in conn.execute(
            "SELECT DISTINCT url FROM records WHERE brand_id=? AND source_id='dtc_reviews'", (brand_id,)))
    missing = [url for url in by_url if url not in matched_urls]
    if root and not any(host_key(url) == host for url in matched_urls):
        missing.append(root["url"])
    checkpoint = (brand_id, host, scope_hash, json.dumps({"ids": sorted(new_anchor), "note": coverage_note}), full_scan_at)
    return checkpoint, missing, coverage_note


def _record(brand_id, listing, channel, row):
    body = clean_text(row["body"]) if isinstance(row.get("body"), str) else ""
    if not body:
        return None
    url = listing["url"]
    author = clean_text(row["author"]) if isinstance(row.get("author"), str) else ""
    date = _date(row.get("date"))
    rid = row.get("id")
    if rid and row["method"] == "structured_review":
        rid = urljoin(url, str(rid))
    if not rid:
        basis = "\n".join([listing.get("asin") or canonical_url(url), author, str(row.get("date") or ""), body])
        rid = hashlib.sha256(basis.encode()).hexdigest()
    rating = re.search(r"[0-5](?:[.,]\d+)?", str(row.get("rating") or ""))
    return dict(brand_id=brand_id, link_id=listing.get("link_id"),
                product_id=None if listing.get("product_id") == OTHER_PRODUCT_ID else listing.get("product_id"),
                external_id=f"{brand_id}:{host_key(url)}:{rid}", dimension="voc", data_type="product_review",
                channel=channel, platform=listing.get("platform") or channel, body=body, title=row.get("title") or "",
                author=author, url=row.get("url") or url, occurred_at=date, region=listing.get("marketplace"),
                metrics={"rating": float(rating[0].replace(",", "."))} if rating else {},
                raw={"listing_id": listing.get("id"), "asin": listing.get("asin"), "listing_url": url,
                     "review_date": row.get("date"), "date_basis": "published" if date else "first_observed",
                     "collection_method": row["method"], "text_scope": row.get("text_scope", "full")})


def _collect(conn, brand, channel, source_id):
    brand_id = brand["id"]
    key = sellersprite_key(conn) if channel == "amazon" else ""
    previous = conn.execute("SELECT last_status FROM source_brand_runs WHERE brand_id=? AND source_id=?",
                            (brand_id, source_id)).fetchone()
    known_by_url = {}
    # Reconcile older pages periodically as shops can pin or reorder reviews.
    if previous and previous["last_status"] == "ok" and datetime.now(timezone.utc).weekday() != 0:
        for record_id, listing_url in conn.execute("""
            SELECT external_id, json_extract(raw_json, '$.listing_url') FROM records
            WHERE brand_id=? AND source_id=? AND json_valid(raw_json)
        """, (brand_id, source_id)):
            known_by_url.setdefault(listing_url, set()).add(record_id)
    records, targets, failures = {}, set(), []
    store_retries = {}
    limited_hosts = {}
    for listing in _targets(conn, brand_id, channel):
        try:
            url = listing["url"] = normalize_url(listing["url"])
            listing["asin"] = listing.get("asin") or extract_asin(url)
            target = (host_key(url), listing["asin"] or canonical_url(url))
            if target in targets:
                continue
            targets.add(target)
            if channel == "dtc" and target[0] in limited_hosts:
                raise StorefrontUnavailable(limited_hosts[target[0]])
            if channel == "amazon" and not listing["asin"]:
                raise FetchError("店铺尚未发现 ASIN，请查看销售监控的 Listing 发现状态")
            pages = _amazon_pages(listing, key) if channel == "amazon" else _dtc_pages(listing)
            known = known_by_url.get(url, set())
            page_ids = set()
            for page_num, page in enumerate(pages, 1):
                batch = [_record(brand_id, listing, channel, row) for row in page]
                items = {r["external_id"]: r for r in batch if r}
                records.update(items)
                if items and items.keys() <= known:
                    method = next(iter(items.values()))["raw"]["collection_method"]
                    # A widget's first page can consist entirely of pinned reviews.
                    if method == "amazon_public" or (method == "judgeme" and page_num > 1):
                        break
                    if method == "sellersprite":
                        dates = [item["occurred_at"] for item in items.values()]
                        if all(dates) and dates == sorted(dates, reverse=True):
                            break
                if items and items.keys() <= page_ids:
                    raise FetchError("评论分页重复，已保留读到的正文")
                page_ids.update(items)
        except StorefrontUnavailable as exc:
            host = host_key(listing["url"])
            if "429" in str(exc):
                limited_hosts[host] = str(exc)
            store_retries.setdefault(host, []).append((listing, str(exc)))
        except (FetchError, ValueError, KeyError, TypeError) as exc:
            failures.append(f"{listing.get('asin') or listing.get('url')}：{exc}")
    checkpoints = []
    for host, pending in store_retries.items():
        pending = _catalog_widget_reviews(host, brand, pending, records)
        if not pending:
            continue
        try:
            checkpoint, missing, note = _read_store_feed(conn, brand_id, host, [item for item, _ in pending], records)
            checkpoints.append(checkpoint)
            if note:
                failures.append(note)
            failures.extend(f"{url}：店铺评论流中未匹配到此商品的公开正文" for url in missing)
        except (FetchError, ValueError) as exc:
            for listing, reason in pending:
                failures.append(f"{listing['url']}：{reason}；Judge.me 店铺评论流：{exc}")
    if not targets and not failures:
        return CollectionBatch(status="skipped", error="没有启用的销售渠道 Listing")
    error = "；".join(failures)
    status = "ok"
    if failures:
        status = "partial" if records or len(failures) < len(targets) else "error"
    def save_checkpoints(db):
        db.executemany("""INSERT INTO sales_review_feed_runs(brand_id,host,scope_hash,anchor_json,full_scan_at)
            VALUES(?,?,?,?,?) ON CONFLICT(brand_id,host) DO UPDATE SET
            scope_hash=excluded.scope_hash, anchor_json=excluded.anchor_json, full_scan_at=excluded.full_scan_at""",
                       checkpoints)

    return CollectionBatch(records.values(), status=status, error=error,
                           on_persisted=save_checkpoints if checkpoints else None)


def collect_amazon_reviews(conn, brand):
    return _collect(conn, brand, "amazon", "amazon_reviews")


def collect_dtc_reviews(conn, brand):
    return _collect(conn, brand, "dtc", "dtc_reviews")
