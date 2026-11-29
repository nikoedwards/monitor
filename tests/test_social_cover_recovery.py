import sqlite3
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import patch

from server import db as storage
from server import scheduler
from server.connectors import base
from server.connectors.creators.base import CreatorPost
from server.connectors.registry import get_spec
from server.post_covers import _original_image, post_image_url


class CoverTests(unittest.TestCase):
    def test_default_images_and_unrelated_pages_are_rejected(self):
        self.assertEqual(post_image_url("x", "https://pbs.twimg.com/profile_images/123/me.jpg"), "")
        self.assertEqual(post_image_url("linkedin", "https://media.licdn.com/dms/company-logo/123"), "")
        with patch("server.post_covers.fetch_text", return_value=(
            '<meta property="og:url" content="https://www.facebook.com/other/posts/999">'
            '<meta property="og:image" content="https://scontent.xx.fbcdn.net/test.jpg">'
        )):
            self.assertEqual(_original_image("facebook", "https://www.facebook.com/brand/posts/123"), "")

    @patch("server.post_covers.fetch_json")
    def test_x_reads_attached_video_preview_only(self, fetch):
        tweet = {"id": "2126336786293203379", "author": {"screen_name": "brand"}}
        fetch.return_value = {"tweet": tweet}
        url = "https://x.com/brand/status/2126336786293203379"
        self.assertEqual(_original_image("x", url), "")
        image = "https://pbs.twimg.com/ext_tw_video_thumb/123/preview.jpg"
        tweet["media"] = {"all": [{"type": "video", "thumbnail_url": image}]}
        self.assertEqual(_original_image("x", url), image)


class RecoveryTests(unittest.TestCase):
    def test_failed_write_remains_due_after_reopen_then_recovers_once(self):
        spec = get_spec("social_accounts")
        with tempfile.TemporaryDirectory() as tmp, patch.object(storage, "DB_PATH", Path(tmp) / "monitor.db"):
            with storage.db() as conn:
                conn.executescript(storage.SCHEMA)
                conn.execute("INSERT INTO brands(id,name,slug,created_at,updated_at) VALUES ('brand','Brand','brand',CURRENT_TIMESTAMP,CURRENT_TIMESTAMP)")
                conn.execute("INSERT INTO sources(id,name,category,created_at) VALUES ('social_accounts','Social','social',CURRENT_TIMESTAMP)")
                conn.execute("INSERT INTO links(id,brand_id,dimension,channel,platform,url,status,created_at,updated_at) VALUES "
                             "('link','brand','marketing','social','x','https://x.com/brand','active',CURRENT_TIMESTAMP,CURRENT_TIMESTAMP)")
            def read_posts(conn, *args):
                self.assertFalse(conn.in_transaction, "network fetch held a transaction")
                return [CreatorPost(platform="x", external_id=str(i), url=f"https://x.com/brand/status/{i}",
                                    title=f"Post {i}", author="brand") for i in (1, 2)]
            insert = base.insert_record_if_new
            def interrupt(conn, row):
                if row["title"] == "Post 2":
                    raise sqlite3.OperationalError("simulated interrupted write")
                return insert(conn, row)
            with patch.object(scheduler, "REGISTRY", [spec]), \
                 patch("server.connectors.social.collect_api_account", side_effect=read_posts) as fetch:
                with patch.object(base, "insert_record_if_new", side_effect=interrupt):
                    scheduler._run_due_collections(social_only=True)
                with storage.db() as conn:
                    self.assertIsNone(conn.execute("SELECT last_collect_at FROM links").fetchone()[0])
                    self.assertEqual(conn.execute("SELECT count(*) FROM records").fetchone()[0], 0)
                    self.assertEqual(conn.execute("SELECT last_status FROM source_brand_runs").fetchone()[0], "error")
                scheduler._run_due_collections(social_only=True)
                scheduler._run_due_collections(social_only=True)
                with storage.db() as conn:
                    self.assertEqual(conn.execute("SELECT count(*) FROM records").fetchone()[0], 2)
                    self.assertEqual(conn.execute("SELECT last_status FROM source_brand_runs").fetchone()[0], "ok")
                    now = datetime.now(timezone.utc)
                    conn.execute("UPDATE links SET last_status='network',last_collect_at=?", ((now-timedelta(minutes=59)).isoformat(),))
                    self.assertFalse(scheduler._collector_is_due(conn, spec.id, "brand", "daily", now))
                    self.assertTrue(scheduler._collector_is_due(conn, spec.id, "brand", "daily", now+timedelta(minutes=2)))
                self.assertEqual(fetch.call_count, 2)
