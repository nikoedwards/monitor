import sqlite3
import unittest
from unittest.mock import patch

from fastapi import HTTPException

from server.connectors.social import collect_social_accounts
from server.db import SCHEMA
from server.fetchers import FetchError
from server.domains.brands import create_link, update_link
from server.domains.content import list_records, marketing_summary
from server.domains.insights import _summary_records
from server.instagram_accounts import account_links, profile_handle, seed_plaud_accounts
from server.instagram_worker import manifest, apply_result, capture, import_verified
from server.instagram_sources import Embeds
from server.records import insert_record
from server.schemas import LinkIn, LinkUpdate


class InstagramAccountsTest(unittest.TestCase):
    def setUp(self):
        self.conn = sqlite3.connect(":memory:")
        self.addCleanup(self.conn.close)
        self.conn.row_factory = sqlite3.Row
        self.conn.executescript(SCHEMA)
        self.conn.execute("INSERT INTO brands(id, name, slug, created_at, updated_at) VALUES ('b', 'Plaud', 'plaud', '2026-12-01', '2026-12-01')")
        self.global_account = create_link(LinkIn(brand_id="b", dimension="marketing", channel="social",
                                                  platform="instagram", url="https://instagram.com/PLAUD_official/?ref=x"), self.conn)
        seed_plaud_accounts(self.conn)
        self.links = {profile_handle(row["url"]): row["id"] for row in account_links(self.conn, "b")}

    def test_seed_preserves_identity_metadata_edits_and_deletions(self):
        self.assertEqual(len(self.links), 12)
        self.assertEqual(self.global_account["id"], self.links["plaud_official"])
        updated = update_link(self.links["plaudsg"], LinkUpdate(region="东南亚"), self.conn)
        self.assertEqual(updated["region"], "东南亚")
        self.assertTrue(updated["config"]["verification_url"])
        self.conn.execute("DELETE FROM links WHERE id=?", (self.links["plaud_uk"],))
        seed_plaud_accounts(self.conn)
        self.assertEqual(len(account_links(self.conn, "b")), 11)
        with self.assertRaises(HTTPException) as error:
            create_link(LinkIn(brand_id="b", dimension="marketing", channel="social", platform="instagram",
                               url="https://www.instagram.com/PLAUDSG/?ref=a"), self.conn)
        self.assertEqual(error.exception.status_code, 409)

    def test_corrects_legacy_singapore_link_without_recreating_it(self):
        link_id = self.links["plaudsg"]
        self.conn.execute("DELETE FROM settings WHERE key='migration.plaud_instagram_sg_handle.v2.b'")
        self.conn.execute("UPDATE links SET url='https://www.instagram.com/plaud_sg/', region='SG', "
                          "status='paused', last_status='blocked' WHERE id=?", (link_id,))
        seed_plaud_accounts(self.conn)
        link = self.conn.execute("SELECT * FROM links WHERE id=?", (link_id,)).fetchone()
        self.assertEqual((profile_handle(link["url"]), link["status"], link["region"]), ("plaudsg", "paused", "SG"))
        self.assertIsNone(link["last_status"])
        self.assertIn("https://www.facebook.com/plaud.sg", link["config_json"])
        self.assertEqual(len(account_links(self.conn, "b")), 12)

    @patch("server.connectors.social._public_social_posts", side_effect=FetchError("HTTP 429"))
    @patch("server.connectors.social_api._get")
    def test_discovery_fallback_verifies_media_and_refreshes_existing_records(self, get, public):
        self.conn.executemany("INSERT INTO settings(key,value,updated_at) VALUES (?,?,'2026-12-06')",
                              [("instagram_actor_id", "123"), ("meta_access_token", "test-only")])
        media = {"id": "999", "username": "plaud_hk", "permalink": "https://www.instagram.com/p/BA/",
                 "timestamp": "2026-12-01T11:00:00+0000", "caption": "Public post"}
        account = {"username": "PLAUD_HK", "media": {"data": [media]}}
        get.return_value = {"business_discovery": account}
        link_id = self.links["plaud_hk"]
        brand = {"id": "b", "_social_link_id": link_id, "_force_collect": True}
        post, = collect_social_accounts(self.conn, brand)
        self.assertEqual(post["external_id"], f"b:{link_id}:instagram:64")
        self.assertEqual(post["raw"]["provider"], "instagram_business_discovery")
        insert_record(self.conn, post)
        self.assertFalse(collect_social_accounts(self.conn, brand))
        for updates in [{"username": "other"}, {"permalink": "https://example.org/p/BA/"}, {"timestamp": ""}]:
            account["media"]["data"] = [{**media, **updates}]
            self.assertFalse(collect_social_accounts(self.conn, brand))
            self.assertEqual(self.conn.execute("SELECT last_status FROM links WHERE id=?", (link_id,)).fetchone()[0], "blocked")
        account["media"]["data"] = []
        self.assertFalse(collect_social_accounts(self.conn, brand))
        self.assertEqual(self.conn.execute("SELECT last_status FROM links WHERE id=?", (link_id,)).fetchone()[0], "blocked")

    def test_host_defers_browser_and_worker_applies_only_a_current_active_link(self):
        link_id = self.links["plaud_hk"]
        with patch.dict("os.environ", {"MONITOR_INSTAGRAM_OFFICIAL_WORKER": "1"}), \
             patch("server.connectors.public_social.fetch_text", return_value="<html></html>"), \
             patch("server.connectors.public_social.run_browser_job") as launch:
            collect_social_accounts(self.conn, {"id": "b", "_force_collect": True, "_social_link_id": link_id})
            launch.assert_not_called()
        account, = manifest(self.conn)
        self.assertEqual((account["id"], account["last_status"]), (link_id, "worker_pending"))
        result = {"account": account, "posts": [{
            "platform": "instagram", "author_handle": "plaud_hk", "external_id": "1",
            "url": "https://www.instagram.com/p/one/", "body": "Public post",
        }]}
        self.conn.execute("UPDATE links SET status='paused' WHERE id=?", (link_id,))
        self.assertEqual(apply_result(self.conn, result)["status"], "superseded")
        self.conn.execute("UPDATE links SET status='active' WHERE id=?", (link_id,))
        self.assertEqual(apply_result(self.conn, result), {"status": "ok", "created": 1})
        self.assertEqual(apply_result(self.conn, result)["status"], "superseded")
        self.assertEqual(self.conn.execute("SELECT link_id FROM records").fetchone()[0], link_id)
        self.assertEqual(manifest(self.conn), [])

    def test_worker_recovers_previous_memory_errors_and_records_platform_failures(self):
        self.conn.execute("UPDATE links SET last_status='error', last_error=? WHERE id=?",
                          ("Browser collector deferred: available memory 381 MiB < 384 MiB", self.links["plaud_fr"]))
        account, = manifest(self.conn)
        self.assertEqual(apply_result(self.conn, {"account": account, "error": "Instagram 当前未公开提供此账号主页。"}),
                         {"status": "blocked", "created": 0})

    def test_manual_collect_fetches_only_the_selected_link(self):
        with patch("server.connectors.social._public_social_posts", return_value=[]) as fetch:
            collect_social_accounts(self.conn, {"id": "b", "_force_collect": True,
                                                "_social_link_id": self.links["plaud_japan"]})
        fetch.assert_called_once_with("instagram", "https://www.instagram.com/plaud_japan/")
        self.assertEqual(self.conn.execute("SELECT count(*) FROM links WHERE last_collect_at IS NOT NULL").fetchone()[0], 1)

    def test_verified_backfill_is_scoped_idempotent_and_preserves_scheduler_clock(self):
        item = {"url": "https://www.instagram.com/plaud_hk/reel/BA/",
                "published_at": "2025-12-01T03:00:00Z", "title": "Verified post"}
        link_id = self.links["plaud_hk"]
        with self.assertRaises(ValueError):
            import_verified(self.conn, [item, {**item, "url": item["url"].replace("plaud_hk", "someone")}])
        self.assertEqual(self.conn.execute("SELECT count(*) FROM records").fetchone()[0], 0)
        self.assertEqual(import_verified(self.conn, [item])[0]["status"], "created")
        self.assertEqual(import_verified(self.conn, [item])[0]["status"], "existing")
        row, = self.conn.execute("SELECT * FROM records")
        self.assertEqual((row["region"], row["link_id"], row["external_id"]), ("香港", link_id, f"b:{link_id}:instagram:64"))
        self.assertIsNone(self.conn.execute("SELECT last_collect_at FROM links WHERE id=?", (link_id,)).fetchone()[0])

    def test_publisher_embed_requires_matching_attribution_and_post_time(self):
        url = "https://www.instagram.com/reel/BA/"
        sample = (f'<blockquote class="instagram-media" data-instgrm-permalink="{url}">'
                  f'<a href="{url}">A post shared by Plaud (@plaud_hk)</a>'
                  '<time datetime="2026-12-01T12:00:00+08:00"></time></blockquote>')
        for html, expected in [(sample, True), (sample.replace("@plaud_hk", "@partner"), False),
                               (sample.replace("datetime=", "title="), False),
                               (sample.replace(f'href="{url}"', 'href="https://example.com"'), False)]:
            parser = Embeds("plaud_hk", "https://hk.plaud.ai/")
            parser.feed(html)
            self.assertEqual(bool(parser.posts), expected)
            self.assertEqual(parser.links, {url})
            if expected:
                post = parser.posts[url]
                self.assertEqual((post.external_id, post.author_handle, post.occurred_at),
                                 ("64", "plaud_hk", "2026-12-01T12:00:00+08:00"))

    @patch("server.instagram_sources.fetch_text")
    def test_regional_recheck_records_missing_evidence_and_deduplicates_verified_posts(self, fetch):
        handle = "plaud_fr"
        link_id = self.links[handle]
        homepage = '<html><a href="https://www.instagram.com/p/BA/">Instagram</a></html>'
        feed = '<feed xmlns="http://www.w3.org/2005/Atom"></feed>'
        def run():
            self.conn.execute("UPDATE links SET last_status='blocked' WHERE id=?", (link_id,))
            account, = manifest(self.conn)
            self.assertTrue(account["publisher_only"])
            result, = capture([account])
            return apply_result(self.conn, result)
        fetch.side_effect = [homepage, feed]
        self.assertEqual(run(), {"status": "awaiting_source", "created": 0})
        self.assertFalse(manifest(self.conn))
        self.assertIn("/p/BA/", self.conn.execute("SELECT last_error FROM links WHERE id=?", (link_id,)).fetchone()[0])
        feed = feed.replace("</feed>", '<entry><content type="html"><![CDATA['
                            '<blockquote class="instagram-media" data-instgrm-permalink="https://www.instagram.com/plaud_fr/p/BA/">'
                            '<time datetime="2026-12-01T12:00:00Z"></time></blockquote>'
                            ']]></content></entry></feed>')
        fetch.side_effect = [homepage, feed, homepage, feed]
        self.assertEqual(run(), {"status": "ok", "created": 1})
        self.assertEqual(run(), {"status": "ok", "created": 0})
        self.assertEqual(self.conn.execute("SELECT link_id FROM records").fetchone()[0], link_id)

    def test_combined_and_filtered_feed_metrics_trend_and_summary(self):
        for handle, path in [("plaud_official", "p/shared"), ("plaud_japan", "reel/shared"),
                             ("plaud_japan", "p/local")]:
            insert_record(self.conn, {"source_id": "social_accounts", "brand_id": "b", "dimension": "marketing",
                          "channel": "social", "platform": "instagram", "data_type": "social_post",
                          "link_id": self.links[handle], "body": "Plaud post", "metrics": {"likes": 4},
                          "occurred_at": "2026-12-01", "url": f"https://www.instagram.com/{path}/"})
        base = dict(brand_id="b", channel="social", platform="instagram", start_date="2026-12-01", end_date="2026-12-06")
        for handle, count in [(None, 2), ("plaud_official", 1), ("plaud_japan", 2), ("plaudsg", 0)]:
            link_id = self.links.get(handle)
            with self.subTest(handle=handle):
                feed = list_records(conn=self.conn, **base, link_id=link_id)["records"]
                summary = marketing_summary(conn=self.conn, **base, link_id=link_id)
                evidence = _summary_records(self.conn, "b", "marketing", "social", base["start_date"], base["end_date"],
                                            {"link_id": link_id, "platform": "instagram"})
                self.assertEqual((len(feed), summary["total"], len(evidence)), (count, count, count))
                self.assertEqual(summary["total_likes"], count * 4)
                self.assertEqual(sum(point["total"] for point in summary["trend"]), count)
                if link_id:
                    self.assertTrue(all(record["link_id"] == link_id for record in feed + evidence))
