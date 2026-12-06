import json
import sqlite3
import unittest
from unittest.mock import patch

from server import ai
from server.connectors.collectors import _reddit_listing_payloads
from server.db import SCHEMA
from server.domains.common import query_records
from server.domains.content import marketing_summary
from server.domains.integrations import query_dataset
from server.records import insert_record, insert_record_if_new
from server.reddit_review import review_batch
from server.relevance import marketing_payload_relevance


class ComuReviewTests(unittest.TestCase):
    def setUp(self):
        self.conn = sqlite3.connect(":memory:")
        self.addCleanup(self.conn.close)
        self.conn.row_factory = sqlite3.Row
        self.conn.executescript(SCHEMA)
        self.brand = {"id": "b", "name": "Comu"}
        self.conn.execute("INSERT INTO brands(id,name,created_at,updated_at) VALUES('b','Comu','','')")
        self.config = patch("server.ai.get_config", return_value={"llm_api_key": "test"}).start()
        self.addCleanup(patch.stopall)

    def add(self, rid, title, body, hub=False):
        data = {"data": {"children": [{"data": {"permalink": f"/r/test/comments/{rid}/", "title": title,
                                               "selftext": body}}]}}
        raw = _reddit_listing_payloads(data, self.brand, "" if hub else "Comu",
                                       scope="subreddit:ComuAi" if hub else "site")[0]
        self.assertTrue(marketing_payload_relevance(raw, self.brand)[0])
        insert_record(self.conn, {**raw, "id": rid})
        return raw

    def view(self, queue=False):
        return {r["id"]: r for r in query_records(self.conn, {"channel": "community", "reddit_review_queue": queue})}

    def test_historical_and_new_candidates_share_review_and_reporting(self):
        self.add("product", "Switching from Plaud", "Using the Action Pro for meetings now")
        self.add("slang", "Des discord avec une comu active et sympa ?", "")
        self.add("short", "I used mine yesterday", "")
        self.add("hub", "Firmware thread", "", hub=True)
        self.assertEqual(set(self.view()), {"hub"})
        def classify(cfg, system, prompt):
            self.assertEqual({p["id"] for p in json.loads(prompt)["posts"]}, {"product", "slang", "short"})
            return json.dumps({"reviews": [
                {"id": "product", "status": "confirmed", "reason": "在比较实际使用的设备", "quote": "Action Pro"},
                {"id": "slang", "status": "rejected", "reason": "在找活跃社群", "quote": "comu active et sympa"},
                {"id": "short", "status": "uncertain", "reason": "看不出指哪款产品", "quote": ""},
            ]})
        with patch("server.ai.call_llm", side_effect=classify) as model:
            review_batch(self.conn)
            review_batch(self.conn)
        model.assert_called_once()
        self.assertEqual(set(self.view()), {"product", "hub"})
        summary = marketing_summary(brand_id="b", channel="community", conn=self.conn)
        self.assertEqual(summary["posts"], 2)
        audit = query_dataset(dataset="reddit_relevance_reviews", brand_id="b", conn=self.conn, limit=1)
        self.assertEqual(audit["counts"], {"confirmed": 1, "uncertain": 1, "rejected": 1, "pending": 0})
        self.assertEqual(len(audit["rows"]), 1)
        queue = self.view(True)
        self.assertEqual({k: v["raw"]["comu_review"]["status"] for k, v in queue.items()},
                         {"slang": "rejected", "short": "uncertain"})

    def test_model_failure_and_ungrounded_rejection_remain_recoverable(self):
        self.add("post", "Which one should I get?", "I keep running out of minutes on mine.")
        with patch("server.ai.call_llm", side_effect=ai.LlmError("timeout")) as model:
            review_batch(self.conn)
            review_batch(self.conn)
        model.assert_called_once()
        self.assertEqual(self.view(True)["post"]["raw"]["comu_review"]["status"], "pending")
        self.conn.execute("UPDATE records SET raw_json=json_remove(raw_json,'$.comu_review.retry_at')")
        output = {"reviews": [{"id": "post", "status": "rejected", "reason": "误判", "quote": "invented evidence"}]}
        with patch("server.ai.call_llm", return_value=json.dumps(output)):
            review_batch(self.conn)
        self.assertEqual(self.view(True)["post"]["raw"]["comu_review"]["status"], "pending")

    def test_absent_credentials_do_not_discard_posts(self):
        self.add("post", "Action Pro?", "")
        self.config.return_value = {}
        with patch("server.ai.call_llm") as model:
            review_batch(self.conn)
        model.assert_not_called()
        self.assertIn("post", self.view(True))

    def test_fuller_post_reopens_review_and_configured_feed_takes_precedence(self):
        post = self.add("same", "Any thoughts?", "Short preview.")
        response = {"reviews": [{"id": "same", "status": "uncertain", "reason": "预览太短", "quote": ""}]}
        with patch("server.ai.call_llm", return_value=json.dumps(response)):
            review_batch(self.conn)
        self.assertEqual(self.view(True)["same"]["raw"]["comu_review"]["status"], "uncertain")
        full = {**post, "body": "I switched from Plaud to the Action Pro and can now record my whole meeting."}
        insert_record_if_new(self.conn, full)
        self.assertNotIn("comu_review", self.view(True)["same"]["raw"])
        insert_record_if_new(self.conn, {**post, "raw": {"scope": "subreddit:ComuAi", "collection_mode": "official_hub"}})
        insert_record_if_new(self.conn, post)
        self.assertEqual(self.view()["same"]["body"], full["body"])
        self.assertFalse(self.view(True))
