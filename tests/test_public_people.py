from datetime import datetime, timezone
from unittest import TestCase
from unittest.mock import patch

from server.connectors.hiring import public_people as public


class PublicPeopleTests(TestCase):
    url = "https://www.linkedin.com/in/test-person/"
    brand = {"name": "Example", "official_website": "https://example.com"}
    source = "https://example.com/news/interview"
    post_url = "https://www.linkedin.com/posts/test-person_launch-activity-123-abc"
    other_url = "https://www.linkedin.com/posts/other-person_mentions-activity-111-abc"
    stale = "Thu, 24 Apr 2025 16:23:55 GMT"

    def capture(self, author=None, article=None):
        date = datetime.now(timezone.utc).isoformat()
        site_feed = f"""<feed><entry><published>{date}</published><link rel="alternate" href="{self.source}"/>
                    <content>{article or 'Example CEO and Co-founder Ada Example said hello.'}</content></entry></feed>"""
        def hits(query, limit, known):
            if "/in/" in query:
                return [("Wrong Person - Director at Example", self.stale,
                         "https://www.linkedin.com/in/other-person/", "other-index"),
                        ("Ada Example - Co-founder &amp; CEO at Example".replace("&amp;", "&"), self.stale,
                         self.url, "profile-index")]
            return [("Mention", date, self.other_url, "other-post"), ("Post", date, self.post_url, "index")]
        page = {"final_url": self.post_url, "json_ld": [{"@type": "SocialMediaPosting",
                "author": {"url": author or self.url}, "articleBody": "Product launch", "datePublished": date}]}
        with patch.object(public, "_hits", side_effect=hits), patch.object(public, "fetch_bytes", return_value=site_feed.encode()), patch.object(public, "fetch_page", return_value=page) as fetch:
            result = public.public_capture({"profile_url": self.url}, self.brand)
            if result[0]:
                fetch.assert_called_once_with(self.post_url, timeout=9)
            return result

    def test_matches_profile_company_role_and_original_author(self):
        profile, posts = self.capture()
        self.assertEqual((profile.name, profile.title, profile.company), ("Ada Example", "Co-founder & CEO", "Example"))
        self.assertEqual(profile.raw["source_url"], self.source)
        self.assertEqual([(p.url, p.text) for p in posts], [(self.post_url, "Product launch")])

    def test_mentions_and_quoted_authors_are_excluded(self):
        profile, posts = self.capture(author="https://www.linkedin.com/in/someone-else/")
        self.assertEqual(profile.status, "partial")
        self.assertEqual(posts, [])

    def test_stale_index_without_employment_corroboration_is_insufficient(self):
        self.assertEqual(self.capture(article="Ada Example met the Example CEO."), (None, []))
