from contextlib import nullcontext

import json
import sqlite3
import unittest
from unittest.mock import patch

from fastapi import BackgroundTasks, HTTPException

from server.connectors.hiring.base import ActivityRef, ProfileRef, ProfileSnapshot, RenderResult
from server.connectors.hiring.linkedin import LinkedInPeopleProvider
from server.connectors.hiring.runner import _record_activities, discover_linkedin_people_candidates, run_linkedin_people_collection
from server.db import SCHEMA, _repair_linkedin_people
from server.domains.hiring import (
    create_employee,
    employee_history,
    import_company_employees,
    list_activities,
    update_employee,
    update_employee_monitor_selection,
)
from server.schemas import LinkedInMonitorSelectionIn, LinkedInProfileIn, LinkedInProfileUpdate
from server.util import utc_now


class _FakePeopleProvider:
    def expand_profiles(self, conn, link):
        return []

    def fetch_profile(self, conn, profile):
        return ProfileSnapshot(
            name="Ada Example",
            headline="VP of AI",
            title="VP of AI",
            is_active=True,
            raw={"provider": "fake"},
        )

    def fetch_activities(self, conn, profile):
        return []


class _FakeCompanyPeopleProvider(_FakePeopleProvider):
    def expand_profiles(self, conn, link):
        return [
            ProfileRef(
                profile_url="https://www.linkedin.com/in/ada-example/",
                external_id="ada-example",
                name="Ada Example",
            ),
            ProfileRef(
                profile_url="https://www.linkedin.com/in/grace-example/",
                external_id="grace-example",
                name="Grace Example",
            ),
        ]


class HiringPeopleTests(unittest.TestCase):
    def setUp(self):
        fallback = patch("server.connectors.hiring.runner.public_capture", return_value=(None, []))
        self.public_capture = fallback.start()
        self.addCleanup(fallback.stop)
        self.conn = sqlite3.connect(":memory:")
        self.conn.row_factory = sqlite3.Row
        self.conn.executescript(SCHEMA)
        now = utc_now()
        self.conn.execute(
            "INSERT INTO brands (id, name, created_at, updated_at) VALUES ('brand-1', 'Example', ?, ?)",
            (now, now),
        )

    def tearDown(self):
        self.conn.close()

    def test_manual_profile_is_created_as_monitored_focus_person(self):
        profile = create_employee(
            LinkedInProfileIn(
                brand_id="brand-1",
                profile_url="https://www.linkedin.com/in/ada-example/",
                name="Ada Example",
                title="AI Director",
                notes="重点关注 AI 团队",
            ),
            self.conn,
        )

        self.assertTrue(profile["monitor"])
        self.assertEqual(profile["source_type"], "manual")
        self.assertEqual(profile["snapshot_count"], 0)

        updated = update_employee(
            profile["id"], LinkedInProfileUpdate(monitor=False), self.conn
        )
        self.assertFalse(updated["monitor"])

    def test_create_triggers_first_capture_only_for_added_person(self):
        other = create_employee(LinkedInProfileIn(brand_id="brand-1", profile_url="https://www.linkedin.com/in/other/"), self.conn)
        tasks = BackgroundTasks()
        new = create_employee(LinkedInProfileIn(brand_id="brand-1", profile_url="https://www.linkedin.com/in/new/"),
                              self.conn, tasks)
        self.assertEqual(len(tasks.tasks), 1)
        task = tasks.tasks[0]
        with patch("server.db.db", return_value=nullcontext(self.conn)), patch(
            "server.connectors.hiring.runner.pick_people_provider", return_value=_FakePeopleProvider()
        ):
            task.func(*task.args)
            task.func(*task.args)
        new_row = employee_history(new["id"], self.conn)["profile"]
        self.assertTrue(new_row["last_profile_success_at"])
        self.assertEqual(new_row["snapshot_count"], 1)
        self.assertEqual(new_row["change_count"], 0)
        self.assertIsNone(employee_history(other["id"], self.conn)["profile"]["last_attempt_at"])

    def test_rejects_non_linkedin_profile_url(self):
        with self.assertRaises(HTTPException) as ctx:
            create_employee(
                LinkedInProfileIn(
                    brand_id="brand-1",
                    profile_url="https://example.com/ada",
                ),
                self.conn,
            )
        self.assertEqual(ctx.exception.status_code, 400)

    def test_collection_records_profile_change_and_preserves_it_on_same_day_rerun(self):
        profile = create_employee(
            LinkedInProfileIn(
                brand_id="brand-1",
                profile_url="https://www.linkedin.com/in/ada-example/",
                name="Ada Example",
                title="AI Director",
            ),
            self.conn,
        )

        provider = _FakePeopleProvider()
        with patch(
            "server.connectors.hiring.runner.pick_people_provider",
            return_value=provider,
        ):
            first = run_linkedin_people_collection(self.conn, {"id": "brand-1"})
            provider.fetch_profile = lambda *_: ProfileSnapshot(name="Ada Example", title="CTO", company="A")
            second = run_linkedin_people_collection(self.conn, {"id": "brand-1"})
            repeat = run_linkedin_people_collection(self.conn, {"id": "brand-1"})

        self.assertEqual(first["profile_changes"], 0)
        self.assertEqual(second["profile_changes"], 1)
        self.assertEqual(repeat["profile_changes"], 0)
        history = employee_history(profile["id"], self.conn)
        self.assertEqual(len(history["snapshots"]), 1)
        self.assertTrue(history["snapshots"][0]["changes"])
        self.assertEqual(history["activities"][0]["activity_type"], "profile_change")

    def test_import_company_people_then_bulk_select_focus_profiles(self):
        now = utc_now()
        self.conn.execute(
            """
            INSERT INTO links (id, brand_id, dimension, channel, platform, url, canonical_url,
                cadence, status, config_json, created_at, updated_at)
            VALUES ('people-link', 'brand-1', 'hiring', 'linkedin_people', 'linkedin_people',
                'https://www.linkedin.com/company/example/people/',
                'https://www.linkedin.com/company/example/people', 'daily', 'active', '{}', ?, ?)
            """,
            (now, now),
        )
        manual = create_employee(
            LinkedInProfileIn(
                brand_id="brand-1",
                profile_url="https://www.linkedin.com/in/manual-focus/",
                name="Manual Focus",
            ),
            self.conn,
        )

        with patch(
            "server.connectors.hiring.runner.pick_people_provider",
            return_value=_FakeCompanyPeopleProvider(),
        ):
            summary = discover_linkedin_people_candidates(self.conn, {"id": "brand-1"})
            imported = import_company_employees("brand-1", conn=self.conn)

        self.assertEqual(summary["profiles"], 2)
        self.assertEqual(len(imported["candidates"]), 2)
        self.assertTrue(all(not candidate["monitor"] for candidate in imported["candidates"]))

        selected_id = imported["candidates"][0]["id"]
        result = update_employee_monitor_selection(
            LinkedInMonitorSelectionIn(brand_id="brand-1", profile_ids=[selected_id]),
            self.conn,
        )
        self.assertEqual(result["selected"], 1)
        selected = self.conn.execute(
            "SELECT monitor FROM linkedin_profiles WHERE id = ?", (selected_id,)
        ).fetchone()
        self.assertEqual(selected["monitor"], 1)
        manual_row = self.conn.execute(
            "SELECT monitor FROM linkedin_profiles WHERE id = ?", (manual["id"],)
        ).fetchone()
        self.assertEqual(manual_row["monitor"], 1)

    def test_import_reports_missing_linkedin_cookie_without_fetching_login_page(self):
        now = utc_now()
        self.conn.execute(
            """
            INSERT INTO links (id, brand_id, dimension, channel, platform, url, canonical_url,
                cadence, status, config_json, created_at, updated_at)
            VALUES ('people-link', 'brand-1', 'hiring', 'linkedin_people', 'linkedin_people',
                'https://www.linkedin.com/company/example/people/',
                'https://linkedin.com/company/example/people', 'daily', 'active', '{}', ?, ?)
            """,
            (now, now),
        )
        provider = LinkedInPeopleProvider(cookie="")
        with patch(
            "server.connectors.hiring.runner.pick_people_provider",
            return_value=provider,
        ), patch("server.connectors.hiring.linkedin.render") as render:
            summary = discover_linkedin_people_candidates(self.conn, {"id": "brand-1"})

        self.assertFalse(summary["configured"])
        self.assertEqual(summary["profiles"], 0)
        render.assert_not_called()
        link = self.conn.execute("SELECT last_error FROM links WHERE id = 'people-link'").fetchone()
        self.assertIn("Cookie", link["last_error"])

    def test_linkedin_profile_parser_uses_page_metadata(self):
        page = RenderResult(
            text="Ada Example\nVP of AI",
            title="Ada Example - VP of AI | LinkedIn",
            meta={"og:title": "Ada Example - VP of AI | LinkedIn"},
            status="ok",
            method="http",
            final_url="https://www.linkedin.com/in/ada-example/",
        )
        with patch("server.connectors.hiring.linkedin.render", return_value=page):
            snapshot = LinkedInPeopleProvider().fetch_profile(
                self.conn, {"profile_url": page.final_url}
            )

        self.assertEqual(snapshot.name, "Ada Example")
        self.assertEqual(snapshot.title, "VP of AI")
        self.assertEqual(snapshot.status, "partial")

    def test_linkedin_people_parser_imports_anchor_name(self):
        page = RenderResult(
            html="""
            <ul><li><a href="/in/ada-example/" aria-label="View Ada Example's profile">
              <img alt="Ada Example" src="avatar.jpg"><span>Ada Example</span>
            </a></li></ul>
            """,
            anchors=["/in/ada-example/"],
            status="ok",
            final_url="https://www.linkedin.com/company/example/people/",
        )
        with patch("server.connectors.hiring.linkedin.render", return_value=page):
            refs = LinkedInPeopleProvider().expand_profiles(
                self.conn, {"url": page.final_url}
            )

        self.assertEqual(len(refs), 1)
        self.assertEqual(refs[0].name, "Ada Example")

    def test_linkedin_people_parser_reads_escaped_profile_urls(self):
        page = RenderResult(
            html=r'''<script type="application/json">{"profile":"https:\\/\\/www.linkedin.com\\/in\\/grace-example\\/"}</script>''',
            status="ok",
            final_url="https://www.linkedin.com/company/example/people/",
        )
        with patch("server.connectors.hiring.linkedin.render", return_value=page):
            refs = LinkedInPeopleProvider().expand_profiles(
                self.conn, {"url": page.final_url}
            )

        self.assertEqual([ref.external_id for ref in refs], ["grace-example"])

    def test_linkedin_auth_wall_is_not_saved_as_profile_data(self):
        page = RenderResult(
            text="By clicking Continue to join or sign in, you agree to LinkedIn's",
            title="Sign Up | LinkedIn",
            status="ok",
            final_url="https://www.linkedin.com/uas/login?session_redirect=%2Fin%2Fade-example%2F",
        )
        with patch("server.connectors.hiring.linkedin.render", return_value=page):
            snapshot = LinkedInPeopleProvider().fetch_profile(
                self.conn, {"profile_url": "https://www.linkedin.com/in/ada-example/"}
            )

        self.assertEqual(snapshot.status, "blocked")
        self.assertIn("登录", snapshot.error)

    def test_activity_feed_filters_and_keeps_same_text_posts_with_different_urls(self):
        profile = create_employee(
            LinkedInProfileIn(
                brand_id="brand-1",
                profile_url="https://www.linkedin.com/in/ada-example/",
                name="Ada Example",
            ),
            self.conn,
        )
        _record_activities(
            self.conn,
            profile,
            [
                ActivityRef(text="AI hiring update", url="https://www.linkedin.com/feed/update/urn:li:activity:1", posted_at="2026-10-26T10:00:00Z"),
                ActivityRef(text="AI hiring update", url="https://www.linkedin.com/feed/update/urn:li:activity:2", posted_at="2026-10-27T10:00:00Z"),
                ActivityRef(text="Quarterly planning", url="https://www.linkedin.com/feed/update/urn:li:activity:3", posted_at="2026-10-27T11:00:00Z"),
            ],
        )
        all_items = list_activities("brand-1", conn=self.conn)
        self.assertEqual(len(all_items["activities"]), 3)
        filtered = list_activities(
            "brand-1", activity_type="post", start_date="2026-10-27", keyword="ai", conn=self.conn
        )
        self.assertEqual(len(filtered["activities"]), 1)
        self.assertEqual(filtered["activities"][0]["url"], "https://www.linkedin.com/feed/update/urn:li:activity:2")

    def test_deferred_browser_keeps_public_fallback_and_retries_unverified_person(self):
        from server.browser_jobs import BrowserDeferred
        profile = create_employee(LinkedInProfileIn(
            brand_id="brand-1", profile_url="https://www.linkedin.com/in/ada-example/",
        ), self.conn)
        with (patch("server.connectors.hiring.linkedin.render", side_effect=BrowserDeferred("busy")),
              patch("server.connectors.hiring.runner.public_capture") as public):
            public.return_value = (None, [])
            run_linkedin_people_collection(self.conn, {"id": "brand-1"})
            self.assertIsNone(employee_history(profile["id"], self.conn)["profile"]["last_attempt_at"])
            public.return_value = (ProfileSnapshot(name="Ada Example", title="Director", is_active=True), [])
            run_linkedin_people_collection(self.conn, {"id": "brand-1"})
            self.assertEqual(employee_history(profile["id"], self.conn)["profile"]["snapshot_count"], 1)

    def test_public_collection_through_real_provider_and_blocked_retries(self):
        url = "https://www.linkedin.com/in/ada-example/"
        profile = create_employee(LinkedInProfileIn(brand_id="brand-1", profile_url=url), self.conn)

        def identity(company):
            data = {"@graph": [{"@type": "Person", "url": url, "name": "Ada Example",
                                 "jobTitle": "Director", "worksFor": {"name": company}}]}
            return RenderResult(html=f'<script type="application/ld+json">{json.dumps(data)}</script>', final_url=url)

        def timeline(text):
            def card(author, urn):
                return f'''<article class="feed-shared-update-v2" data-urn="urn:li:activity:{urn}">
                    <a class="update-components-actor__meta-link" href="/in/{author}/">Author</a>
                    <div class="update-components-text">{text}</div></article>'''
            return RenderResult(html=card("ada-example", 123) + card("other", 456) +
                                "<footer>Bahasa Indonesia (Indonesian)</footer>",
                                final_url=url + "recent-activity/all/")

        wall = RenderResult(title="Sign Up | LinkedIn", final_url="https://www.linkedin.com/signup")
        def run(*pages):
            with patch("server.connectors.hiring.linkedin.render", side_effect=pages) as render:
                result = run_linkedin_people_collection(self.conn, {"id": "brand-1"})
                self.assertEqual(render.call_count, len(pages))
                return result

        run(identity("Alpha"), wall)
        history = employee_history(profile["id"], self.conn)
        self.assertEqual(history["profile"]["company"], "Alpha")
        self.assertEqual(history["profile"]["last_status"], "blocked")
        self.assertFalse(history["activities"])
        first = run(identity("Alpha"), timeline("We are hiring."))
        self.assertEqual((first["profile_changes"], first["activities"]), (0, 1))
        changed = run(identity("Beta"), timeline("Edited post"))
        self.assertEqual((changed["profile_changes"], changed["activities"]), (1, 0))
        run(identity("Gamma"), wall)
        run(wall)
        history = employee_history(profile["id"], self.conn)
        person = history["profile"]
        self.assertEqual((person["name"], person["title"], person["company"]), ("Ada Example", "Director", "Beta"))
        self.assertTrue(person["last_attempt_at"])
        self.assertEqual((person["last_status"], person["activity_count"], person["change_count"]), ("blocked", 1, 1))
        self.assertEqual({a["url"] for a in history["activities"]}, {url, "https://www.linkedin.com/feed/update/urn:li:activity:123"})
        self.assertEqual(len(list_activities("brand-1", conn=self.conn)["activities"]), 2)

    def test_cleanup_and_replay_of_historical_auth_wall(self):
        url = "https://www.linkedin.com/in/ada-example/"
        person = create_employee(LinkedInProfileIn(brand_id="brand-1", profile_url=url, name="Sign Up"), self.conn)
        texts = ["By clicking Agree & Join, you agree to the LinkedIn", "Don’t have the app? Get it in the Microsoft Store.",
                 "Bahasa Indonesia (Indonesian)", "简体中文 (Chinese (Simplified))", "正體中文 (Chinese (Traditional))",
                 "Password (6+ characters)", "By clicking Continue to join or sign in, you agree to LinkedIn’s",
                 "LinkedIn is better on the app", "Your California Privacy Choices"]
        for index, text in enumerate(texts):
            self.conn.execute("INSERT INTO linkedin_activities(id, profile_id, brand_id, text, url, created_at) "
                              "VALUES(?, ?, 'brand-1', ?, ?, ?)", (str(index), person["id"], text, url + "recent-activity/all/", utc_now()))
        self.conn.execute("INSERT INTO linkedin_profile_snapshots(id, profile_id, brand_id, snapshot_date, name, created_at) "
                          "VALUES('s', ?, 'brand-1', '2026-09-20', 'Sign Up', ?)", (person["id"], utc_now()))
        _repair_linkedin_people(self.conn)
        _repair_linkedin_people(self.conn)
        wall = RenderResult(title="Sign Up | LinkedIn", text="\n".join(texts), final_url=url)
        with patch("server.connectors.hiring.linkedin.render", return_value=wall) as render:
            run_linkedin_people_collection(self.conn, {"id": "brand-1"})
        self.assertEqual(render.call_count, 1)
        history = employee_history(person["id"], self.conn)
        self.assertEqual((history["activities"], history["snapshots"], history["profile"]["activity_count"]), ([], [], 0))
        self.assertFalse(history["profile"]["name"])
        self.assertEqual(self.conn.execute("SELECT count(*) FROM linkedin_activities").fetchone()[0], 0)

    def test_stale_index_does_not_revert_newer_identity(self):
        provider = _FakePeopleProvider()
        person = create_employee(LinkedInProfileIn(brand_id="brand-1", profile_url="https://www.linkedin.com/in/ada/"),
                                 self.conn)
        with patch("server.connectors.hiring.runner.pick_people_provider", return_value=provider):
            run_linkedin_people_collection(self.conn, {"id": "brand-1"})
            provider.fetch_profile = lambda *_: ProfileSnapshot(name="Ada Example", title="Intern", company="Example",
                raw={"provider": "public_index", "evidence_date": "2020-01-01T00:00:00Z"})
            result = run_linkedin_people_collection(self.conn, {"id": "brand-1"})
        history = employee_history(person["id"], self.conn)
        self.assertEqual(history["profile"]["title"], "VP of AI")
        self.assertEqual(result["profile_changes"], 0)

    def test_authored_public_card_requires_its_own_permalink_and_deduplicates_aliases(self):
        url = "https://www.linkedin.com/in/ada-example/"
        person = create_employee(LinkedInProfileIn(brand_id="brand-1", profile_url=url), self.conn)
        card = '''<article class="main-feed-activity-card">
          <a class="base-main-feed-card__actor-link" href="/in/ada-example/">Ada Example</a>
          <div class="main-feed-activity-card__commentary">Hiring update
            <a href="/posts/other_topic-activity-321-link">Another post</a></div>
          {permalink}</article>'''
        link = '<a class="main-feed-card__overlay" href="/posts/ada_hiring-activity-123-link?trk=public"></a>'
        page = RenderResult(html=card.format(permalink="") + card.format(permalink=link),
                            final_url=url + "recent-activity/all/")
        with patch("server.connectors.hiring.linkedin.render", return_value=page):
            activities = LinkedInPeopleProvider().fetch_activities(self.conn, person)
        self.assertEqual([item.url for item in activities], ["https://www.linkedin.com/posts/ada_hiring-activity-123-link"])
        self.assertEqual(_record_activities(self.conn, person, activities), 1)
        alias = ActivityRef(url="https://www.linkedin.com/feed/update/urn:li:activity:123", text="updated")
        self.assertEqual(_record_activities(self.conn, person, [alias]), 0)
        _repair_linkedin_people(self.conn)
        self.assertEqual(employee_history(person["id"], self.conn)["profile"]["activity_count"], 1)


if __name__ == "__main__":
    unittest.main()
