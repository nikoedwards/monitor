from __future__ import annotations

import sqlite3
import unittest
from datetime import datetime, timedelta, timezone
from urllib.error import HTTPError
from unittest.mock import patch

from server.connectors.registry import sync_to_db
from server.db import SCHEMA
from server.domains.sources import monitoring_status
from server.domains.brands import list_links
from server.connectors.reddit_schedule import claim_reddit_collection, finish_reddit_collection
from server.connectors.base import run_collector
from server.connectors.registry import get_spec
from server.connectors.creators.base import CreatorPost
from server.fetchers import FetchError
from server.scheduler import _collector_is_due


class SourceStatusTests(unittest.TestCase):
    def setUp(self):
        self.conn = sqlite3.connect(":memory:")
        self.conn.row_factory = sqlite3.Row
        self.conn.executescript(SCHEMA)
        sync_to_db(self.conn)

    def tearDown(self):
        self.conn.close()

    def test_meta_recovery_deadline_matches_status_and_resets_on_success(self):
        now = datetime.now(timezone.utc)
        for status, error, hours in [
            ("error", "Browser collector deferred: available memory 303 MiB < 384 MiB", 1),
            ("partial", "deferred; Meta first-page recovery only", 1),
            ("ok", "", 24),
        ]:
            self.conn.execute("INSERT OR REPLACE INTO source_brand_runs VALUES ('meta_ads','brand-1',?,?,?,0)",
                              (now.isoformat(), status, error))
            deadline = now + timedelta(hours=hours)
            self.assertFalse(_collector_is_due(self.conn, "meta_ads", "brand-1", "daily", deadline - timedelta(seconds=1)))
            self.assertTrue(_collector_is_due(self.conn, "meta_ads", "brand-1", "daily", deadline))
            sources = monitoring_status(brand_id="brand-1", conn=self.conn)["sources"]
            self.assertEqual(next(s["next_collect_at"] for s in sources if s["id"] == "meta_ads"), deadline.isoformat())

    def reddit_link(self):
        self.conn.execute("""INSERT INTO links
            (id, brand_id, dimension, channel, platform, url, status, last_status, config_json, created_at, updated_at)
            VALUES ('hub', 'brand-1', 'marketing', 'community', 'reddit', 'r/PLAUDAI', 'active', 'blocked', '{}', '', '')""")

    def test_legacy_reddit_failure_is_due_even_after_successful_brand_run(self):
        self.reddit_link()
        now = datetime.now(timezone.utc)
        self.conn.execute("INSERT INTO source_brand_runs VALUES ('reddit_search','brand-1',?,'ok','',0)", (now.isoformat(),))
        self.assertTrue(_collector_is_due(self.conn, "reddit_search", "brand-1", "daily", now))
        self.conn.execute("UPDATE links SET status = 'paused'")
        self.assertFalse(_collector_is_due(self.conn, "reddit_search", "brand-1", "daily", now))

    @patch.dict("server.config.CREDENTIALS", {"reddit_bearer_token": "test"})
    def test_reddit_rate_limit_persists_and_recovers(self):
        self.reddit_link()
        brand = {"id": "brand-1", "name": "PLAUD"}
        spec = get_spec("reddit_search")
        now = datetime.now(timezone.utc)
        response = HTTPError("https://www.reddit.com", 429, "Too Many Requests", {"Retry-After": "10800"}, None)
        with patch("server.fetchers._open", side_effect=response) as fetch:
            failed = run_collector(self.conn, spec, brand)
            self.assertEqual(failed["status"], "error")
            due = datetime.fromisoformat(failed["next_retry_at"])
            self.assertGreaterEqual(due, now + timedelta(hours=3))
            self.assertFalse(_collector_is_due(self.conn, spec.id, brand["id"], "daily", due - timedelta(seconds=1)))
            self.assertTrue(_collector_is_due(self.conn, spec.id, brand["id"], "daily", due))
            self.assertEqual(run_collector(self.conn, spec, brand)["status"], "skipped")
            fetch.assert_called_once()
        status = monitoring_status(brand_id=brand["id"], conn=self.conn)
        source = next(s for s in status["sources"] if s["id"] == spec.id)
        self.assertEqual(source["next_collect_at"], due.isoformat())
        with patch("server.domains.brands.SCHEDULER_ENABLED", True):
            link = list_links(brand_id=brand["id"], conn=self.conn)["links"][0]
        self.assertEqual((link["last_status"], link["next_retry_at"]), ("blocked", due.isoformat()))
        self.assertTrue(link["last_collect_at"])
        self.conn.execute("UPDATE reddit_collection_schedule SET retry_at = ?", (now.isoformat(),))
        post = {"title": "Community update", "permalink": "/r/PLAUDAI/comments/abc123/post/"}
        with patch("server.connectors.collectors.fetch_json", side_effect=[
            {"data": {"children": [{"data": post}]}}, {"data": {"children": []}},
        ]):
            result = run_collector(self.conn, spec, brand)
        self.assertEqual((result["status"], result["created"]), ("ok", 1))
        self.assertEqual(self.conn.execute("SELECT failures, retry_at FROM reddit_collection_schedule").fetchone()[:], (0, None))
        self.assertFalse(_collector_is_due(self.conn, spec.id, brand["id"], "daily", now + timedelta(hours=6)))
        self.assertEqual(list_links(conn=self.conn)["links"][0]["last_status"], "ok")

    @patch.dict("server.config.CREDENTIALS", {"reddit_bearer_token": "test"})
    def test_partial_reddit_run_retries_despite_successful_search(self):
        self.reddit_link()
        with patch("server.connectors.collectors.fetch_json", side_effect=[
            FetchError("HTTP Error 403: Forbidden"), {"data": {"children": []}},
        ]):
            result = run_collector(self.conn, get_spec("reddit_search"), {"id": "brand-1", "name": "PLAUD"})
        self.assertEqual(result["status"], "partial")
        self.assertIn("r/PLAUDAI", result["error"])
        self.assertIn("403", result["error"])
        self.assertIn("next_retry_at", result)

    def test_reddit_backoff_caps_and_an_interrupted_attempt_can_be_reclaimed(self):
        now = datetime.now(timezone.utc)
        claim_reddit_collection(self.conn, "brand-1", now)
        self.assertIsNone(claim_reddit_collection(self.conn, "brand-1", now))
        now += timedelta(hours=1)
        for hours in (1, 2, 4, 6, 6):
            lease = claim_reddit_collection(self.conn, "brand-1", now)
            self.assertIsNotNone(lease)
            result = {"status": "error"}
            finish_reddit_collection(self.conn, "brand-1", lease, result, now)
            now += timedelta(hours=hours)
            self.assertEqual(result["next_retry_at"], now.isoformat())

    @patch.dict("server.config.CREDENTIALS", {"reddit_bearer_token": ""})
    @patch("server.connectors.redlisten.fetch_json")
    def test_keyless_provider_switch_collects_real_ids_and_rejects_stale_data(self, fetch):
        self.reddit_link()
        now = datetime.now(timezone.utc)
        self.conn.execute("INSERT INTO reddit_collection_schedule (brand_id, failures, retry_at) VALUES ('brand-1',3,?)",
                          ((now + timedelta(hours=6)).isoformat(),))
        url = "https://www.reddit.com/r/PLAUDAI/comments/abc123/example/"
        post = {"title": "Community news", "url": url, "created_utc": now.timestamp()}
        preview = {"subreddit": "r/plaudai", "updated": now.isoformat(), "newest_posts": [post]}
        search = {"keyword": "plaud", "updated": now.isoformat(), "sample_posts": []}
        fetch.side_effect = [preview, search, preview, search, {**preview, "updated": "2001-01-01T00:00:00Z"}, search]
        brand = {"id": "brand-1", "name": "PLAUD"}
        spec = get_spec("reddit_search")
        for count in (1, 0):
            result = run_collector(self.conn, spec, brand)
            self.assertEqual((result["status"], result["created"]), ("ok", count))
        record = self.conn.execute("SELECT external_id, url, occurred_at, raw_json FROM records").fetchone()
        self.assertEqual(record[:3], ("brand-1:reddit:abc123", url, now.replace(microsecond=0).isoformat()))
        self.assertIn("https://redlisten.com/r/plaudai", record["raw_json"])
        failed = run_collector(self.conn, spec, brand)
        self.assertEqual(failed["status"], "partial")
        self.assertIn("24 小时", failed["error"])
        self.assertIn("next_retry_at", failed)

    def test_brand_status_uses_brand_run_instead_of_global_source_stats(self):
        self.conn.execute(
            "UPDATE sources SET last_collect_at = ?, last_status = ?, item_count = ? WHERE id = ?",
            ("2026-09-18T01:00:00+00:00", "error", 99, "youtube_search"),
        )
        self.conn.execute(
            """
            INSERT INTO source_brand_runs
                (source_id, brand_id, last_collect_at, last_status, last_error, item_count)
            VALUES (?, ?, ?, ?, ?, ?)
            """,
            ("youtube_search", "brand-1", "2026-09-18T02:00:00+00:00", "ok", "", 3),
        )

        result = monitoring_status(brand_id="brand-1", dimension="marketing", conn=self.conn)
        youtube = next(item for item in result["sources"] if item["id"] == "youtube_search")
        self.assertEqual(youtube["last_status"], "ok")
        self.assertEqual(youtube["last_collect_at"], "2026-09-18T02:00:00+00:00")
        self.assertEqual(youtube["item_count"], 3)

        other = monitoring_status(brand_id="brand-2", dimension="marketing", conn=self.conn)
        other_youtube = next(item for item in other["sources"] if item["id"] == "youtube_search")
        self.assertIsNone(other_youtube["last_status"])
        self.assertIsNone(other_youtube["last_collect_at"])
        self.assertEqual(other_youtube["item_count"], 0)

    def social_link(self, platform, status="ok", last=None):
        self.conn.execute(
            "INSERT INTO links (id, brand_id, dimension, channel, platform, url, status, last_status, last_collect_at, last_error, created_at, updated_at) "
            "VALUES (?, 'brand-1', 'marketing', 'social', ?, ?, 'active', ?, ?, ?, '2026-01-01', '2026-01-01')",
            (platform, platform, f"https://www.{platform}.com/example/", status, last, "test error" if status == "error" else ""),
        )

    @patch("server.connectors.social._public_social_posts", side_effect=FetchError("HTTP 429"))
    @patch("server.connectors.social._youtube_posts", return_value=([CreatorPost(platform="youtube", external_id="v1", url="https://youtube.com/watch?v=v1", title="Post", body="Post")], "channel"))
    def test_partial_failure_still_inserts_successful_posts_and_surfaces_error(self, youtube, instagram):
        self.social_link("instagram")
        self.social_link("youtube")
        result = run_collector(self.conn, get_spec("social_accounts"), {"id": "brand-1", "_force_collect": True})
        self.assertEqual(result["created"], 1)
        self.assertEqual(result["status"], "partial")
        self.assertIn("instagram", result["error"])
        run = self.conn.execute("SELECT * FROM source_brand_runs WHERE source_id='social_accounts'").fetchone()
        self.assertEqual(run["last_status"], "partial")
        self.assertEqual(self.conn.execute("SELECT count(*) FROM records").fetchone()[0], 1)

    @patch("server.connectors.social._public_social_posts", side_effect=FetchError("HTTP 429"))
    def test_blocked_account_keeps_its_precise_status_even_when_batch_empty(self, instagram):
        self.social_link("instagram")
        result = run_collector(self.conn, get_spec("social_accounts"), {"id": "brand-1", "_force_collect": True})
        self.assertEqual(result["status"], "blocked")
        self.assertEqual(result["created"], 0)

    def test_failed_account_retries_hourly_despite_successful_daily_brand_run(self):
        now = datetime.now(timezone.utc).replace(microsecond=0)
        last = (now - timedelta(hours=2)).isoformat()
        self.social_link("instagram", "error", last)
        self.social_link("youtube", "ok", last)
        self.conn.execute("INSERT INTO source_brand_runs VALUES ('social_accounts','brand-1',?,'ok','',20)", (last,))
        self.assertTrue(_collector_is_due(self.conn, "social_accounts", "brand-1", "daily", now))
        self.assertFalse(_collector_is_due(self.conn, "social_accounts", "brand-1", "daily", now - timedelta(minutes=90)))
        result = monitoring_status(brand_id="brand-1", dimension="marketing", conn=self.conn)
        social = next(s for s in result["sources"] if s["id"] == "social_accounts")
        self.assertEqual(social["last_status"], "partial")
        self.assertEqual(len(social["accounts"]), 2)
        self.assertEqual(social["next_collect_at"], (now - timedelta(hours=1)).isoformat())

    def test_status_reports_source_specific_next_due_time(self):
        self.conn.execute(
            """
            INSERT INTO source_brand_runs
                (source_id, brand_id, last_collect_at, last_status, last_error, item_count)
            VALUES (?, ?, ?, ?, ?, ?)
            """,
            # Keep the deadline in the future so this assertion stays
            # deterministic as the calendar advances.
            ("youtube_search", "brand-1", "2099-01-01T00:00:00+00:00", "ok", "", 0),
        )

        result = monitoring_status(brand_id="brand-1", dimension="marketing", conn=self.conn)
        youtube = next(item for item in result["sources"] if item["id"] == "youtube_search")

        self.assertEqual(youtube["next_collect_at"], "2099-01-02T00:00:00+00:00")
        self.assertFalse(youtube["due"])


if __name__ == "__main__":
    unittest.main()
