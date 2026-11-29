"""Regression coverage for visual-ad research across sources and legacy rows."""
import json
import sqlite3
import unittest

from server.db import SCHEMA
from server.domains.content import marketing_ads


class AdResearchTests(unittest.TestCase):
    def setUp(self):
        self.conn = sqlite3.connect(":memory:")
        self.addCleanup(self.conn.close)
        self.conn.row_factory = sqlite3.Row
        self.conn.executescript(SCHEMA)

    def add(self, ad_id, source, raw, started="2026-11-01", body=""):
        self.conn.execute("""
            INSERT INTO ad_entities (id, brand_id, source_id, ad_external_id, raw_json,
                creative_body, started_at, first_seen_at, last_seen_at, created_at, updated_at)
            VALUES (?, 'brand', ?, ?, ?, ?, ?, '2026-11-23', '2026-11-29', '', '')
        """, (ad_id, source, ad_id, json.dumps(raw), body, started))

    def ads(self, **filters):
        return marketing_ads(brand_id="brand", start_date="2026-11-23", end_date="2026-11-29",
                             conn=self.conn, compact=True, sort="duration", **filters)["ads"]

    def test_google_screenshot_excluded_before_limit_even_when_longest(self):
        self.add("text", "google_ads", {"google_item": {"4": 1}, "thumbnail_url": "text.png"},
                 "2025-01-01", "图片素材 · 创意 CR123 · 类型 1")
        self.add("video", "google_ads", {"google_item": {"4": "3"}, "video_url": "https://video.example/ad"})
        self.add("image", "google_ads", {"google_item": {"4": 2}}, "2026-01-01")
        self.add("unverified", "google_ads", {"thumbnail_url": "preview.png"})
        self.assertEqual([a["id"] for a in self.ads(creative_format="visual", limit=1)], ["image"])
        self.assertEqual(self.ads(creative_format="video")[0]["video_url"], "https://video.example/ad")
        text = self.ads(creative_format="text")[0]
        self.assertEqual(text["creative_format"], "text")
        self.assertIsNone(text["body"])
        self.assertEqual(self.ads(creative_format="unknown")[0]["id"], "unverified")
        self.assertEqual(len(self.ads()), 4)

    def test_meta_copy_does_not_hide_visual_media(self):
        self.add("image", "meta_ads", {"snapshot": {"display_format": "IMAGE"}}, body="Same copy")
        self.add("video", "meta_ads", {"snapshot": {"cards": [{"video_sd_url": "https://video.example/ad"}]}}, body="Same copy")
        self.add("unknown", "meta_ads", {"ad_snapshot_url": "https://example.test"})
        self.assertEqual({a["creative_format"] for a in self.ads(creative_format="visual")}, {"image", "video"})
