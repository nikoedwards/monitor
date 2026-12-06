import json
import sqlite3
import unittest
from unittest.mock import patch

from server.brand_identity import advertiser_relevant, creator_visible
from server.brand_sources import reconcile_marketing_sources, review_legacy_ads
from server.creator_brand_review import review_batch
from server.db import SCHEMA
from server.domains.common import query_records
from server.records import insert_record
from server.relevance import google_news_match_evidence


class BrandReviewTests(unittest.TestCase):
    def setUp(self):
        self.conn = sqlite3.connect(":memory:")
        self.addCleanup(self.conn.close)
        self.conn.row_factory = sqlite3.Row
        self.conn.executescript(SCHEMA)
        for key, name in (("bee", "Bee"), ("comulytic", "Comu"), ("omi", "Omi")):
            self.conn.execute("INSERT INTO brands(id,name,slug,created_at,updated_at) VALUES (?,?,?,'a','a')",
                              (key, name, key))

    def test_source_seed_is_idempotent_and_preserves_disabled_accounts(self):
        reconcile_marketing_sources(self.conn)
        self.conn.execute("UPDATE links SET status='paused' WHERE brand_id='bee' AND platform='x'")
        reconcile_marketing_sources(self.conn)
        self.assertEqual(4, self.conn.execute("SELECT COUNT(*) FROM links").fetchone()[0])
        self.assertEqual("paused", self.conn.execute("SELECT status FROM links WHERE platform='x'").fetchone()[0])

    def test_false_matches_across_brands_and_channels(self):
        for brand, text in (("Bee", "Sacramento Bee"), ("Friend", "Best gift for your furry friend"),
                            ("Omi", "OMI mission in Mozambique"), ("Comu", "COMU Business Club"),
                            ("Pocket AI", "Pocket AI external graphics card"), ("PLAUD", "Félix Plaud trial")):
            with self.subTest(brand=brand):
                self.assertFalse(creator_visible(brand.casefold(), {"title":text, "raw":{"query":brand}}))
                self.assertIsNone(google_news_match_evidence(brand, brand, text))
        self.assertFalse(advertiser_relevant("bee", "Bee Cool Air Conditioning", "", {}))
        self.assertFalse(advertiser_relevant("omi", "OMI MedTech", "", {}))
        self.assertFalse(advertiser_relevant("omi", "Omi", "", {"advertiser_id": "AR42"}))
        self.assertTrue(advertiser_relevant("omi", "Omi", "", {"advertiser_id": "AR42", "verified_advertiser":True}))
        self.assertTrue(advertiser_relevant("plaud", "Plaud LLC", "", {}))
        self.assertTrue(advertiser_relevant("bee", "Amazon", "", {}, ["https://www.bee.computer/"]))

    def test_archive_review_uses_only_public_text_and_checks_the_quote(self):
        for rid, text in (("good", "Testing Comu at my meeting"), ("bad", "COMU student club"),
                          ("invented", "Comu at an event"), ("queryonly", "Generic video editing")):
            insert_record(self.conn, {"id":rid, "brand_id":"comulytic", "channel":"creators", "dimension":"marketing",
                         "source_id":"youtube_search", "data_type":"creator_post", "title":text, "body":text,
                         "raw":{"matched_queries":["Comu Note Pro"]}})
        verdicts = [{"id":"good","relevant":True,"quote":"Testing Comu at my meeting"},
                    {"id":"bad","relevant":False}, {"id":"invented","relevant":True,"quote":"not in the post"}]
        with patch("server.creator_brand_review.ai.get_config", return_value={"llm_api_key":"test"}), patch(
                "server.creator_brand_review.ai.call_llm", return_value=json.dumps({"results":verdicts})) as llm:
            self.assertEqual(3, review_batch(self.conn))
            self.assertTrue(all("Comu Note Pro" not in item["text"] for item in json.loads(llm.call_args.args[2])))
        self.conn.execute("UPDATE records SET raw_json=json_set(raw_json,'$.brand_review_retry_at',1) WHERE id='invented'")
        with patch("server.creator_brand_review.ai.get_config", return_value={"llm_api_key":"test"}), patch(
                "server.creator_brand_review.ai.call_llm", return_value=json.dumps({"results":[verdicts[-1]]})):
            self.assertEqual(1, review_batch(self.conn))
        method = self.conn.execute("SELECT json_extract(raw_json,'$.brand_review_v1.method') FROM records WHERE id='invented'").fetchone()[0]
        self.assertEqual("ai_uncertain", method)
        rows = query_records(self.conn, {"brand_id":"comulytic", "channel":"creators"}, limit=10)
        self.assertEqual(["good"], [row["id"] for row in rows])

    def test_historical_ad_and_lifecycle_are_hidden_together(self):
        for ad_id, name in (("bad", "Bee Cool Air Conditioning"), ("good", "Bee")):
            self.conn.execute("INSERT INTO ad_entities(id,brand_id,source_id,ad_external_id,page_name,"
                              "first_seen_at,last_seen_at,created_at,updated_at) VALUES (?,'bee','google_ads',?,?,'a','a','a','a')",
                              (ad_id, ad_id, name))
        review_legacy_ads(self.conn)
        self.assertEqual(["good"], [r["id"] for r in self.conn.execute("SELECT id FROM visible_ad_entities")])
        self.assertEqual(2, self.conn.execute("SELECT COUNT(*) FROM ad_entities").fetchone()[0])

    def test_regional_official_post_stays_exclusively_in_social(self):
        reconcile_marketing_sources(self.conn)
        for rid, channel, source in (("official", "social", "social_accounts"), ("duplicate", "creators", "instagram_listening"),
                                     ("creator", "creators", "instagram_listening")):
            insert_record(self.conn, {"id":rid, "brand_id":"bee", "channel":channel, "dimension":"marketing",
                          "source_id":source, "platform":"instagram", "title":"My Bee Pioneer",
                          "data_type":"creator_post" if channel=="creators" else "social_post",
                          "url":"https://www.instagram.com/p/" + ("B" if rid=="creator" else "A"),
                          "metrics":{"author_handle":"reviewer" if rid=="creator" else "bee.computer"},
                          "raw":{"brand_review_v1":{"brand":"bee","relevant":True}}})
        rows = query_records(self.conn, {"brand_id":"bee"}, limit=10)
        self.assertEqual({"official","creator"}, {row["id"] for row in rows})
