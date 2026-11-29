import json
import sqlite3
import unittest
from unittest.mock import patch

from server.connectors.collectors import (
    _GOOGLE_PLAY_REVIEW_COUNTRIES,
    _google_play_detail,
    _google_play_review_payloads,
    _google_play_discover_app_ids,
    collect_google_play,
)


SCHEMA = """
CREATE TABLE links (
  id TEXT PRIMARY KEY,
  brand_id TEXT,
  product_id TEXT,
  platform TEXT,
  url TEXT,
  region TEXT,
  status TEXT,
  last_collect_at TEXT,
  last_status TEXT,
  last_error TEXT,
  updated_at TEXT
);
"""


class GooglePlayCollectorTests(unittest.TestCase):
    def setUp(self):
        self.conn = sqlite3.connect(":memory:")
        self.conn.row_factory = sqlite3.Row
        self.conn.executescript(SCHEMA)

    def tearDown(self):
        self.conn.close()

    @patch("server.connectors.collectors.fetch_text")
    def test_google_play_distinguishes_observed_zero_from_missing(self, fetch):
        for ratings, expected in [('{"ratingCount":0}', 0), ('{}', None)]:
            fetch.return_value = '<script type="application/ld+json">{"name":"Alpha","aggregateRating":' + ratings + '}</script>'
            result = _google_play_detail({"id": "a"}, "com.alpha", "US")
            self.assertEqual(result["metrics"]["rating_count"] if result else None, expected)

    @patch("server.connectors.collectors._google_play_reviews")
    def test_review_payload_preserves_public_rating_fields(self, reviews):
        reviews.return_value = [{
            "review_id": "review-1",
            "author": "A User",
            "body": "Works well",
            "rating": 4,
            "thumbs_up": 3,
            "occurred_at": "2026-10-27T02:26:39+00:00",
        }]

        payload = _google_play_review_payloads(
            {"id": "brand", "name": "Brand"},
            "com.example.app",
            "US",
        )[0]

        self.assertEqual("google_play_reviews", payload["source_id"])
        self.assertEqual("google_play", payload["platform"])
        self.assertEqual(4, payload["metrics"]["rating"])
        self.assertEqual("US", payload["region"])
        self.assertIn("com.example.app", payload["url"])

    @patch("server.connectors.collectors.fetch_text")
    def test_download_bucket_without_ratings(self, fetch):
        for label, floor in [("500+", 500), ("10K+", 10000), ("5M+", 5000000), ("1B+", 1000000000)]:
            with self.subTest(label=label):
                fetch.return_value = (
                    '<script type="application/ld+json">{"name":"Bee AI"}</script>'
                    f'<div>4.8</div><div>reviews</div><div>{label}</div><div>Downloads</div>'
                )
                result = _google_play_detail({"id": "bee"}, "com.bee.android", "JP")
                self.assertEqual(result["metrics"], {"downloads_lower_bound": floor, "google_play_installs": None})
                self.assertEqual(result["raw"]["downloads_label"], label)

    @patch("server.connectors.collectors.fetch_text")
    def test_install_count_requires_matching_package_and_visible_bucket(self, fetch):
        for package, floor, count, expected in [
            ("com.example.app", 10000, 11875, 11875),
            ("com.other.app", 10000, 11875, None),
            ("com.example.app", 5000, 11875, None),
            ("com.example.app", 10000, 9999, None),
        ]:
            with self.subTest(package=package, floor=floor, count=count):
                app = [None] * 78
                app[13] = ["10,000+", floor, count, "10K+"]
                app[77] = [package]
                data = json.dumps([None, [None, None, app]])
                fetch.return_value = (
                    '<script type="application/ld+json">{"name":"Example"}</script>'
                    "<script>AF_initDataCallback({key: 'ds:5', hash: '10', data:" + data + "});</script>"
                    "<div>10K+</div><div>Downloads</div>"
                )
                result = _google_play_detail({"id": "sample"}, "com.example.app", "US")
                self.assertEqual(result["metrics"]["google_play_installs"], expected)

    @patch("server.connectors.collectors._google_play_detail")
    @patch("server.connectors.collectors._google_play_review_payloads")
    @patch("server.connectors.collectors._google_play_discover_app_ids")
    def test_collect_discovers_public_app_and_fetches_us_jp(self, discover, reviews, detail):
        discover.return_value = ["com.example.app"]
        detail.side_effect = lambda brand, app_id, country, **kwargs: {
            "data_type": "app_metric",
            "platform": "google_play",
            "region": country,
        }
        reviews.side_effect = lambda brand, app_id, country, **kwargs: [{
            "source_id": "google_play_reviews",
            "data_type": "user_voice",
            "platform": "google_play",
            "region": country,
        }]

        payloads = collect_google_play(self.conn, {"id": "brand", "name": "Brand"})

        self.assertEqual(set(_GOOGLE_PLAY_REVIEW_COUNTRIES), {
            item["region"] for item in payloads if item["data_type"] == "user_voice"
        })
        self.assertEqual(len(_GOOGLE_PLAY_REVIEW_COUNTRIES), reviews.call_count)
        self.assertEqual(2, detail.call_count)

    @patch("server.connectors.collectors._google_play_discover_app_ids")
    def test_ios_only_configuration_does_not_discover_unrelated_android_app(self, discover):
        self.conn.execute(
            "INSERT INTO links (id, brand_id, platform, url, status) VALUES "
            "('friend-ios', 'friend', 'app_store', 'https://apps.apple.com/us/app/id6739473884', 'active')"
        )
        self.assertEqual([], collect_google_play(self.conn, {"id": "friend", "name": "Friend"}))
        discover.assert_not_called()

    @patch("server.connectors.collectors.fetch_text")
    @patch("server.connectors.collectors._google_play_search_app_ids")
    def test_discovery_requires_official_domain_not_brand_substring(self, search, fetch):
        search.return_value = ["sg.omi"]
        fetch.return_value = '<script type="application/ld+json">{"name":"Omi - Dating & Meet Friends","author":{"name":"MatchUp UK Limited","url":"https://omi.sg"}}</script>'
        self.assertEqual([], _google_play_discover_app_ids({"name": "Omi", "official_website": "https://omi.me"}))


if __name__ == "__main__":
    unittest.main()
