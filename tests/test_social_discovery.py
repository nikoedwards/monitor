import json
import unittest
from unittest.mock import patch
from urllib.error import HTTPError

from server.connectors.social_discovery import indexed_public_posts, linkedin_public_posts
from server.fetchers import FetchError


class PublicIndexTests(unittest.TestCase):
    @patch("server.connectors.social_discovery.run_browser_job")
    @patch("server.connectors.social_discovery.fetch_bytes")
    def test_index_requires_original_account_and_keeps_date_provenance(self, feed, browser):
        links = ["https://news.google.com/rss/articles/" + k for k in ("abc", "def", "ghi")]
        feed.return_value = ("<rss><channel>" + "".join(
            f'<item><source url="https://www.facebook.com">Facebook</source><link>{link}</link>'
            "<title>Actual news - Facebook</title><pubDate>Mon, 02 Nov 2026 08:58:59 GMT</pubDate></item>"
            for link in links) + "</channel></rss>").encode()
        own_url = "https://www.facebook.com/brand/videos/new/123/"
        browser.return_value = {"destinations": ["https://www.facebook.com/someone/posts/123/", ""]}
        batch = indexed_public_posts("facebook", "Brand", {links[0]: own_url})
        self.assertEqual([post.url for post in batch], [own_url])
        self.assertEqual(batch[0].raw["date_source"], "index_pub_date")
        self.assertEqual(batch[0].occurred_at, "2026-11-02T08:58:59+00:00")
        self.assertEqual(batch.unresolved, 1)
        browser.assert_called_once_with("social_index", {"links": links[1:]})
        browser.return_value = {"destinations": ["", "", ""]}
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
