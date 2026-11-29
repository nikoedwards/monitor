import json
import sqlite3
import unittest
from datetime import datetime, timezone
from unittest.mock import patch
from urllib.parse import parse_qs, urlparse

from server.connectors.creators.base import CreatorPost
from server.connectors.creators.public_search import PublicSearchCreatorProvider
from server.connectors.creators.products import match_record_to_products
from server.connectors.creators.thirdparty import ThirdPartyCreatorProvider
from server.connectors.creators.x_api import XApiCreatorProvider
from server.connectors.public_social import _tiktok_embed_posts
from server.fetchers import FetchError


class CreatorRecoveryTests(unittest.TestCase):
    def test_short_model_name_matches_only_in_configured_brand_account_caption(self):
        product = {"id": "1", "name": "PLAUD NotePin S", "signals": []}
        record = {"body": "Meet NotePin S.", "raw": {"official_account_brand": "PLAUD"}}
        self.assertEqual(match_record_to_products(record, [product])[0]["product_id"], "1")
        self.assertEqual(match_record_to_products({**record, "raw": {}}, [product]), [])
        self.assertEqual(match_record_to_products({**record, "body": "Meet One."}, [{**product, "name": "PLAUD One"}]), [])

    def setUp(self):
        self.conn = sqlite3.connect(":memory:")
        self.addCleanup(self.conn.close)

    @patch("server.connectors.creators.thirdparty.fetch_json")
    def test_tiktok_search_returns_only_dated_recent_videos(self, fetch):
        now = int(datetime.now(timezone.utc).timestamp())
        item = {"aweme_id": "123", "create_time": now, "author": {"unique_id": "creator"},
                "statistics": {"play_count": 420}, "desc": "Product review"}
        fetch.return_value = {"data": {"data": [
            {"type": 1, "aweme_info": item},
            {"type": 1, "aweme_info": {**item, "aweme_id": "456", "create_time": now - 172800}},
        ]}}
        posts = ThirdPartyCreatorProvider("tiktok", "test").collect(self.conn, {}, ["a b"])
        self.assertEqual([(p.url, p.views) for p in posts], [("https://www.tiktok.com/@creator/video/123", 420)])
        params = parse_qs(urlparse(fetch.call_args.args[0]).query)
        self.assertEqual((params["name"], params["period"]), (["a b"], ["1"]))

    @patch("server.connectors.creators.thirdparty.fetch_json")
    def test_instagram_account_search_reads_public_timeline(self, fetch):
        user = {"pk": "123", "username": "creator"}
        node = {"id": "456", "shortcode": "abc", "taken_at_timestamp": int(datetime.now(timezone.utc).timestamp())}
        fetch.side_effect = [{"data": {"users": [{"user": user}]}}, {"data": {"posts": [{"node": node}]}}]
        posts = ThirdPartyCreatorProvider("instagram", "test").collect(self.conn, {}, ["Product", "#Product"])
        self.assertEqual([p.url for p in posts], ["https://www.instagram.com/p/abc/"])
        self.assertNotIn("search_query_evidence", posts[0].raw)
        self.assertIn("/instagram/search?text=Product", fetch.call_args_list[0].args[0])
        self.assertIn("/instagram/user/posts?user_id=123", fetch.call_args_list[1].args[0])

    @patch("server.connectors.creators.public_search.collect_instagram_public")
    @patch("server.connectors.creators.public_search.discover_profile_urls", side_effect=FetchError("offline"))
    def test_configured_brand_link_survives_search_outage(self, _search, profile):
        self.conn.execute("CREATE TABLE links(id, brand_id, platform, dimension, channel, status, created_at, url)")
        self.conn.execute("INSERT INTO links VALUES(1, 'a', 'instagram', 'marketing', 'social', 'active', 1, "
                          "'https://www.instagram.com/creator/')")
        profile.return_value = [CreatorPost("instagram", "1", occurred_at=datetime.now(timezone.utc).isoformat())]
        posts = PublicSearchCreatorProvider("instagram").collect(self.conn, {"id": "a"}, ["brand"])
        self.assertEqual([p.external_id for p in posts], ["1"])
        self.assertEqual(posts.status, "partial")

    @patch("server.connectors.public_social.fetch_text")
    def test_tiktok_embed_reads_publication_time_from_video(self, fetch):
        route = "/embed/@creator"
        feed = {"userInfo": {"uniqueId": "creator"}, "videoList": [{"id": "123"}, {"id": "456"}]}
        item = {"id": "123", "createTime": 1704067200, "stats": {"playCount": 200}}
        detail = {"__DEFAULT_SCOPE__": {"webapp.video-detail": {"itemInfo": {"itemStruct": item}}}}
        def script(key, value):
            return f'<script id="{key}">{json.dumps(value)}</script>'
        fetch.side_effect = [
            script("__FRONTITY_CONNECT_STATE__", {"source": {"data": {route: feed}}}),
            script("__UNIVERSAL_DATA_FOR_REHYDRATION__", detail), FetchError("unavailable"),
        ]
        posts = _tiktok_embed_posts("https://www.tiktok.com/@creator", "creator", 2)
        self.assertEqual(posts.status, "partial")
        self.assertEqual([(p.occurred_at, p.views) for p in posts], [("2024-01-01T00:00:00+00:00", 200)])

    @patch("server.connectors.creators.x_api.fetch_json")
    def test_x_distinguishes_empty_results_and_invalid_responses(self, fetch):
        provider = XApiCreatorProvider("test")
        fetch.return_value = {"meta": {"result_count": 0}}
        self.assertEqual(provider.collect(self.conn, {}, ["brand"]), [])
        fetch.return_value = {"errors": [{"title": "Forbidden"}]}
        with self.assertRaises(FetchError):
            provider.collect(self.conn, {}, ["brand"])
