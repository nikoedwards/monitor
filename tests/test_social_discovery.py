import json
import unittest
from unittest.mock import patch
from urllib.error import HTTPError
from urllib.parse import parse_qs

from server.connectors.social_discovery import _index_destinations, indexed_public_posts, linkedin_public_posts
from server.fetchers import FetchError


class PublicIndexTests(unittest.TestCase):
    @patch("server.connectors.social_discovery.fetch_bytes_post")
    @patch("server.connectors.social_discovery.fetch_text")
    def test_reader_matches_reordered_results_and_skips_missing_links(self, reader, submit):
        page = '<div data-n-a-sg="sig" data-n-a-ts="123">'
        reader.side_effect = [page, "<html></html>", page]
        links = [f"https://news.google.com/rss/articles/{i}" for i in range(3)]
        rows = [["wrb.fr", "Fbv4je", json.dumps(["garturlres", f"https://x.com/test/status/{i}"]),
                 None, None, None, str(i)] for i in (2, 0)]
        submit.return_value = (")]}'\n\n" + json.dumps(rows)).encode()
        resolved = _index_destinations(links)
        self.assertEqual(resolved, {links[i]: f"https://x.com/test/status/{i}" for i in (0, 2)})
        form = parse_qs(submit.call_args.args[1].decode())
        self.assertEqual([row[3] for row in json.loads(form["f.req"][0])[0]], ["0", "2"])

    @patch("server.connectors.social_discovery._index_destinations")
    @patch("server.connectors.social_discovery.fetch_bytes")
    def test_index_requires_original_account_and_keeps_date_provenance(self, feed, resolve):
        links = ["https://news.google.com/rss/articles/" + k for k in ("abc", "def", "ghi")]
        feed.return_value = ("<rss><channel>" + "".join(
            f'<item><source url="https://www.facebook.com">Facebook</source><link>{link}</link>'
            "<title>Actual news - Facebook</title><pubDate>Mon, 02 Nov 2026 08:58:59 GMT</pubDate></item>"
            for link in links) + "</channel></rss>").encode()
        own_url = "https://www.facebook.com/brand/videos/new/123/"
        resolve.return_value = {links[1]: "https://www.facebook.com/someone/posts/123/"}
        batch = indexed_public_posts("facebook", "Brand", {links[0]: own_url})
        self.assertEqual([post.url for post in batch], [own_url])
        self.assertEqual(batch[0].raw["date_source"], "index_pub_date")
        self.assertEqual(batch[0].occurred_at, "2026-11-02T08:58:59+00:00")
        self.assertEqual(batch.unresolved, 1)
        resolve.assert_called_once_with(links[1:])
        resolve.return_value = {}
        with self.assertRaises(FetchError):
            indexed_public_posts("facebook", "Brand", {})

    @patch("server.connectors.social_discovery.fetch_text")
    def test_renamed_company_requires_matching_official_website(self, fetch):
        url = "https://www.linkedin.com/company/newname"
        post = {"@type": "SocialMediaPosting", "url": "https://www.linkedin.com/posts/newname_launch-activity-123-abc",
                "datePublished": "2026-11-02T08:58:59Z", "text": "Announcement", "author": {"url": url}}
        old = FetchError("404")
        old.__cause__ = HTTPError(url, 404, "not found", {}, None)
        for domain in ["newname.example", "unrelated.example"]:
            doc = {"@graph": [{"@type": "Organization", "url": url, "sameAs": f"https://{domain}/"}, post]}
            fetch.side_effect = [old, '<script type="application/ld+json">' + json.dumps(doc) + "</script>"]
            if domain == "newname.example":
                self.assertEqual(linkedin_public_posts("new-name", "https://www.newname.example")[0].url, post["url"])
            else:
                with self.assertRaises(FetchError):
                    linkedin_public_posts("new-name", "https://www.newname.example")
