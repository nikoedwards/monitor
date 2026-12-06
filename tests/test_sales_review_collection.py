import sqlite3
import unittest
from contextlib import nullcontext
from datetime import datetime, timedelta, timezone
from unittest.mock import patch

from server.connectors.base import run_collector
from server.connectors.registry import get_spec
from server.connectors.sales.amazon import ScrapeAmazonProvider
from server.db import SCHEMA
from server.domains.content import voc_records
from server.fetchers import FetchError
from server.scheduler import _collector_is_due, _sales_review_loop


def page(url, html="", json_ld=None):
    return {"final_url": url, "html": html, "json_ld": json_ld or []}


class SalesReviewTests(unittest.TestCase):
    def setUp(self):
        self.conn = sqlite3.connect(":memory:")
        self.addCleanup(self.conn.close)
        self.conn.row_factory = sqlite3.Row
        self.conn.executescript(SCHEMA)
        self.brand = {"id": "brand"}

    def link(self, lid, channel, url, status="active"):
        self.conn.execute("""INSERT INTO links(id,brand_id,dimension,channel,url,status,created_at,updated_at)
            VALUES(?,?,'sales',?,?,?,CURRENT_TIMESTAMP,CURRENT_TIMESTAMP)""",
            (lid, self.brand["id"], channel, url, status))

    def listing(self, lid, parent, asin, monitor=1):
        self.conn.execute("""INSERT INTO sales_listings(id,brand_id,link_id,channel,asin,url,monitor,created_at,updated_at)
            VALUES(?,'brand',?,'amazon',?,?,?,CURRENT_TIMESTAMP,CURRENT_TIMESTAMP)""",
            (lid, parent, asin, f"https://www.amazon.com/dp/{asin}", monitor))

    def test_daily_review_jobs_run_even_with_the_browser_slot_busy(self):
        brand = {"id": "brand"}
        class Brands:
            def execute(self, _sql):
                return [brand]
        with patch("server.scheduler.db", return_value=nullcontext(Brands())), \
                patch("server.scheduler.SCHEDULER_WORK_SLOT") as slot, \
                patch("server.scheduler._collector_is_due", side_effect=[True, False]), \
                patch("server.scheduler.run_collector") as collect, \
                patch("server.scheduler.time.sleep", side_effect=StopIteration):
            with self.assertRaises(StopIteration):
                _sales_review_loop()
        self.assertEqual("dtc_reviews", collect.call_args.args[1].id)
        self.assertEqual(1, collect.call_count)
        slot.acquire.assert_not_called()

    @patch("server.connectors.sales.reviews.fetch_json_post")
    def test_all_active_listings_paginate_dedupe_and_feed_voice(self, post):
        self.link("active", "amazon", "https://www.amazon.com/s?me=A")
        self.link("disabled", "amazon", "https://www.amazon.com/s?me=B", "paused")
        for n in range(4):
            self.listing(f"id{n}", "disabled" if n == 3 else "active", f"B00000000{n}", monitor=n != 2)
        self.conn.execute("INSERT INTO settings(key,value,updated_at) VALUES('sellersprite_secret_key','test',CURRENT_TIMESTAMP)")

        def reply(_url, payload, headers):
            self.assertEqual({"secret-key": "test"}, headers)
            count = 10 if payload["page"] == 1 else 1
            return {"code": "OK", "data": [dict(author="Ada", title="Recorder", date=1772380800000,
                content=f"Battery review {payload['page']} / {n}", star=4) for n in range(count)]}

        post.side_effect = reply
        spec = get_spec("amazon_reviews")
        self.assertEqual("daily", spec.cadence)
        result = run_collector(self.conn, spec, self.brand)
        self.assertEqual(("ok", 22), (result["status"], result["created"]))
        self.assertEqual(4, post.call_count)
        self.assertEqual(0, run_collector(self.conn, spec, self.brand)["created"])
        now = datetime.now(timezone.utc)
        self.assertFalse(_collector_is_due(self.conn, spec.id, "brand", spec.cadence, now))
        self.assertTrue(_collector_is_due(self.conn, spec.id, "brand", spec.cadence, now + timedelta(days=2)))
        view = voc_records(brand_id="brand", start_date="2026-03-01", end_date="2026-03-02",
                           sources="sales_reviews", limit=100, conn=self.conn)
        self.assertEqual(22, len(view["records"]))
        self.assertEqual({4}, {r["metrics"]["rating"] for r in view["records"]})

    @patch("server.connectors.sales.reviews.fetch_page")
    def test_blocked_amazon_detail_fallback_stays_partial_on_repeat(self, fetch):
        url = "https://www.amazon.com/dp/B000000001"
        self.link("single", "amazon", url)
        card = """<div data-hook="review" id="customer_review-R123"><i data-hook="review-body">Good battery</i>
            <span data-hook="review-date">Reviewed in the United States on May 2, 2026</span></div>"""
        fetch.side_effect = lambda u: page(u, card if "/dp/" in u else "<title>Sign in</title>")
        for expected in (1, 0):
            result = run_collector(self.conn, get_spec("amazon_reviews"), self.brand)
            self.assertEqual(("partial", expected), (result["status"], result["created"]))
        stored = self.conn.execute("SELECT * FROM records").fetchone()
        self.assertEqual("2026-05-02", stored["occurred_at"])
        self.assertIn("/gp/customer-reviews/R123", stored["url"])

    @patch("server.connectors.sales.reviews.fetch_json", side_effect=FetchError("Widget unavailable"))
    @patch("server.connectors.sales.reviews.fetch_page")
    def test_independent_sites_keep_real_reviews_on_other_site_failure(self, fetch, _widget):
        self.link("store", "dtc", "store.example/products/item")
        self.link("empty", "dtc", "https://empty.example/products/item")
        self.link("denied", "dtc", "https://blocked.example/products/item")

        def read(url):
            if "blocked" in url:
                raise FetchError("HTTP 429")
            product = {"@type": "Product", "aggregateRating": {"ratingCount": 350}}
            if "store.example" in url:
                product["review"] = {"reviewBody": "Useful for meetings", "datePublished": "2026-11-30",
                                     "author": {"name": "Chris"}, "reviewRating": {"ratingValue": "5"}}
            return page(url, json_ld=[product])

        fetch.side_effect = read
        result = run_collector(self.conn, get_spec("dtc_reviews"), self.brand)
        self.assertEqual(("partial", 1), (result["status"], result["created"]))
        self.assertIn("HTTP 429", result["error"])
        self.assertEqual("store", self.conn.execute("SELECT link_id FROM records").fetchone()[0])

    @patch("server.connectors.sales.reviews.fetch_page", side_effect=FetchError("HTTP 429"))
    @patch("server.connectors.sales.reviews.fetch_json")
    def test_store_feed_scopes_products_and_restarts_from_a_saved_page(self, widget, fetch):
        self.link("active", "dtc", "https://shop.example/products/one")
        self.link("paused", "dtc", "https://shop.example/products/two", "paused")
        def card(i, url):
            return (f'<div class="jdgm-rev" data-review-id="r{i}"><div class="jdgm-rev__body">Text {i}</div>'
                    f'<a class="jdgm-rev__prod-link" href="{url}">Product</a></div>')
        first = {"page": "1", "number_of_product_reviews": 26,
                 "html": card(0, "/products/one") + "".join(card(i, "/products/two") for i in range(1, 25))}
        last = {"page": "2", "html": card(25, "https://unrelated.example/products/one")}
        spec = get_spec("dtc_reviews")
        widget.side_effect = [first, FetchError("HTTP 503"), first, last, first, last]
        for status, count in [("partial", 1), ("ok", 0), ("ok", 0)]:
            result = run_collector(self.conn, spec, self.brand)
            self.assertEqual((status, count), (result["status"], result["created"]))
        self.assertEqual(1, self.conn.execute("SELECT count(*) FROM sales_review_feed_runs").fetchone()[0])
        self.assertEqual("https://shop.example/products/one", self.conn.execute("SELECT url FROM records").fetchone()[0])

    @patch("server.connectors.sales.review_catalog.fetch_json_post")
    @patch("server.connectors.sales.reviews.fetch_json")
    @patch("server.connectors.sales.reviews.fetch_page", side_effect=FetchError("HTTP 429"))
    def test_catalog_matches_exact_product_and_widget_confirms_zero(self, fetch, widget, catalog):
        self.brand["name"] = "Example"
        host = "https://shop.example"
        for handle in ("one", "zero"):
            self.link(handle, "dtc", f"{host}/products/{handle}")
        def variant(handle, product, seller_url):
            return {"url": f"{host}/products/{handle}?variant=4",
                    "seller": {"url": seller_url, "domain": "example.myshopify.com"},
                    "seller_product_id": f"gid://shopify/Product/{product}"}
        variants = [variant("one", 41, host), variant("zero", 42, host), variant("one", 99, "https://elsewhere.example")]
        catalog.return_value = {"result": {"structuredContent": {"products": [{"variants": variants}]}}}
        def reply(url):
            if "product_id=41" in url:
                return {"html": '<div class="jdgm-rev" data-review-id="r1"><p class="jdgm-rev__body">Great sound</p></div>',
                        "total_count": 1}
            self.assertIn("product_id=42", url)
            return {"html": "", "total_count": 0}
        widget.side_effect = reply
        for count in (1, 0):
            result = run_collector(self.conn, get_spec("dtc_reviews"), self.brand)
            self.assertEqual(("ok", count), (result["status"], result["created"]))
        self.assertEqual(2, catalog.call_count)
        self.assertEqual(("one", "Great sound"), tuple(self.conn.execute("SELECT link_id,body FROM records").fetchone()))

    @patch("server.connectors.sales.reviews.fetch_page")
    def test_amazon_public_quote_is_labelled_and_upgraded_by_review_id(self, fetch):
        url = "https://www.amazon.com/dp/B000000001"
        self.link("product", "amazon", url)
        quote = '''<div id="customerReviews"><h3>Customers say</h3><p>AI summary</p>
            <div data-csa-c-item-id="cr-product-insights-detail-page_read-more-link">
            <span><span aria-hidden="true">"</span><span>Good battery</span><span aria-hidden="true">"</span>
            <span aria-hidden="true"> </span></span><a href="/portal/customer-reviews/srp/-/R123">Read more</a></div></div>'''
        fetch.side_effect = lambda u: page(u, quote if "/dp/" in u else "<title>Sign in</title>")
        spec = get_spec("amazon_reviews")
        self.assertEqual(1, run_collector(self.conn, spec, self.brand)["created"])
        self.assertEqual(("Good battery", "excerpt"), tuple(self.conn.execute(
            "SELECT body,json_extract(raw_json,'$.text_scope') FROM records").fetchone()))
        fetch.side_effect = lambda u: page(u, '<div data-hook="review" id="R123"><p data-hook="review-body">Good battery throughout.</p></div>')
        self.assertEqual(0, run_collector(self.conn, spec, self.brand)["created"])
        self.assertEqual(("Good battery throughout.", "full"), tuple(self.conn.execute(
            "SELECT body,json_extract(raw_json,'$.text_scope') FROM records").fetchone()))

    @patch("server.connectors.sales.reviews.fetch_json")
    @patch("server.connectors.sales.reviews.fetch_page")
    def test_judgeme_pages_keep_original_dates_and_recover_after_failure(self, fetch, widget):
        url = "https://shop.example"
        self.link("store", "dtc", url)
        html = """<script>Shopify.shop = "shop.myshopify.com";</script>
            <div class="jdgm-review-widget" data-id="42"></div>"""
        fetch.return_value = page(url, html)

        def card(rid):
            return f"""<div class="jdgm-rev" data-review-id="{rid}"><div class="jdgm-rev__body">Review {rid}</div>
            <span class="jdgm-rev__timestamp" data-content="2026-08-04 22:55:52 UTC"></span></div>"""

        first = {"html": "".join(card(i) for i in range(10)), "total_count": 11}
        second = {"html": card(10), "total_count": 11}
        widget.side_effect = [first, FetchError("HTTP 503"), first, second, first, second]
        spec = get_spec("dtc_reviews")
        for status, added in [("partial", 10), ("ok", 1), ("ok", 0)]:
            result = run_collector(self.conn, spec, self.brand)
            self.assertEqual((status, added), (result["status"], result["created"]))
        self.assertEqual({"2026-08-04T22:55:52+00:00"},
                         {r[0] for r in self.conn.execute("SELECT occurred_at FROM records")})

    @patch("server.connectors.sales.amazon._fetch_amazon_page")
    def test_store_discovery_follows_all_result_pages(self, fetch):
        def result(url):
            n = 2 if "page=2" in url else 3 if "page=3" in url else 1
            following = f'<a class="s-pagination-next" href="/s?me=A&amp;page={n+1}">Next</a>' if n < 3 else ""
            return page(url, f'<div data-component-type="s-search-result" data-asin="B00000000{n}"></div>'
                        + '<a href="/dp/B111111111">Other products</a>' + following)
        fetch.side_effect = result
        refs = ScrapeAmazonProvider().expand(None, {"url": "amazon.com/s?me=A"})
        self.assertEqual(["B000000001", "B000000002", "B000000003"], [r.asin for r in refs])
