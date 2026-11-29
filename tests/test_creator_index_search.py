import json
import unittest
from datetime import datetime, timedelta, timezone
from unittest.mock import Mock, patch

from server.connectors.base import CollectionBatch
from server.connectors.creators.base import CreatorPost
from server.connectors.creators.index_search import IndexedCreatorProvider, _read_post, indexed_posts
from server.connectors.creators.x_api import XApiCreatorProvider
from server.fetchers import FetchError


class IndexedCreatorTests(unittest.TestCase):
    @patch("server.connectors.creators.index_search.fetch_json")
    def test_x_public_embed_verifies_identity_body_and_original_timestamp(self, fetch):
        url = "https://x.com/reviewer/status/2126322572815978804"
        fetch.return_value = {"url": url.replace("x.com", "twitter.com"), "author_name": "Reviewer",
                              "html": "<blockquote><p>PLAUD’s Note Pro</p>Unrelated attribution</blockquote>"}
        post = _read_post("x", url)
        self.assertEqual((post.body, post.author_handle, post.occurred_at[:10]), ("PLAUD’s Note Pro", "reviewer", "2026-11-27"))
        self.assertNotIn("headers", fetch.call_args.kwargs)
        for bad in (url.replace("reviewer", "other"), url[:-1] + "5"):
            with self.assertRaises(FetchError):
                _read_post("x", bad)
        fetch.reset_mock()
        with self.assertRaises(FetchError):
            _read_post("x", url.replace("x.com", "example.com"))
        fetch.assert_not_called()

    @patch("server.connectors.creators.index_search._index_links", return_value=[])
    def test_x_empty_index_has_limited_coverage(self, links):
        from server.connectors.registry import BY_ID
        self.assertFalse(BY_ID["x_search"].needs_credentials)
        result = IndexedCreatorProvider("x").collect(None, {}, ["PLAUD"])
        self.assertEqual((len(result), result.status), (0, "index_empty"))

    @patch("server.connectors.creators.index_search.fetch_text")
    def test_instagram_reads_only_requested_media(self, fetch):
        media = {"code": "real", "pk": "24", "user": {"username": "reviewer"}, "taken_at": 1704067200,
                 "caption": {"text": "NotePin review"}}
        fetch.return_value = '<script type="application/json">' + json.dumps(
            [{"code": "other", "taken_at": 12}, {"media": media}]) + '</script>'
        post = _read_post("instagram", "https://instagram.com/reviewer/reel/real/?ref=search")
        self.assertEqual((post.external_id, post.author_handle, post.body), ("24", "reviewer", "NotePin review"))
        self.assertEqual(post.occurred_at, "2024-01-01T00:00:00+00:00")
        with self.assertRaises(FetchError):
            _read_post("instagram", "https://instagram.com/reel/other/")
        with self.assertRaises(FetchError):
            _read_post("instagram", "https://instagram.com.example.com/reel/real/")
        self.assertEqual(fetch.call_count, 2)

    @patch("server.connectors.creators.index_search.fetch_text")
    def test_tiktok_requires_matching_author_id_and_original_time(self, fetch):
        item = {"id": "123", "author": {"uniqueId": "reviewer"}, "createTime": 1704067200, "desc": "Review"}
        for override in ({"id": "456"}, {"author": {"uniqueId": "other"}}, {"createTime": None}, {"privateItem": True}):
            with self.subTest(override=override):
                state = {"__DEFAULT_SCOPE__": {"webapp.video-detail": {"itemInfo": {"itemStruct": {**item, **override}}}}}
                fetch.return_value = '<script id="__UNIVERSAL_DATA_FOR_REHYDRATION__">' + json.dumps(state) + '</script>'
                with self.assertRaises(FetchError):
                    _read_post("tiktok", "https://www.tiktok.com/@reviewer/video/123")

    @patch("server.connectors.creators.index_search._read_post")
    @patch("server.connectors.creators.index_search._index_destinations")
    @patch("server.connectors.creators.index_search._index_links")
    def test_filters_by_original_caption_and_original_date_and_deduplicates(self, links, resolve, read):
        links.return_value = list("abcd")
        resolve.return_value = dict(zip("abcd", "wxyz"))
        now = datetime.now(timezone.utc)
        recent = CreatorPost("instagram", "1", body="PLAUD NotePin", occurred_at=now.isoformat())
        old = CreatorPost("instagram", "2", body="PLAUD", occurred_at=(now - timedelta(days=8)).isoformat())
        unrelated = CreatorPost("instagram", "3", body="Unrelated", occurred_at=now.isoformat())
        read.side_effect = [recent, old, unrelated, recent]
        result = indexed_posts("instagram", {"_collection_cadence": "weekly"}, ["PLAUD", "#PLAUD"])
        self.assertEqual([row.external_id for row in result], ["1"])
        self.assertEqual(result[0].raw["matched_queries"], ["PLAUD"])

    @patch("server.connectors.creators.index_search.indexed_posts")
    def test_distinguishes_profile_only_and_rate_limit(self, index):
        profiles = Mock()
        profiles.collect.return_value = [CreatorPost("tiktok", "1")]
        provider = IndexedCreatorProvider("tiktok", profiles)
        index.side_effect = [FetchError("timeout"), FetchError("HTTP Error 429")]
        self.assertEqual(provider.collect(None, {}, []).status, "profile_only")
        self.assertEqual(provider.collect(None, {}, []).status, "rate_limited")

    @patch("server.connectors.creators.x_api.fetch_json")
    def test_x_stops_on_permission_and_quota_failures(self, fetch):
        provider = XApiCreatorProvider("test")
        for code, status in ((401, "needs_credential"), (402, "payment_required"),
                             (403, "permission_denied"), (429, "rate_limited")):
            with self.subTest(code=code):
                fetch.reset_mock()
                fetch.side_effect = FetchError(f"HTTP Error {code}")
                batch = provider.collect(None, {}, ["first", "second"])
                self.assertIsInstance(batch, CollectionBatch)
                self.assertEqual(batch.status, status)
                fetch.assert_called_once()
