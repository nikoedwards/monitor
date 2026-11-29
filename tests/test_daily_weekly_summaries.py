import sqlite3
import tempfile
import time
import unittest
from contextlib import ExitStack, closing
from pathlib import Path
from unittest.mock import patch

from server.db import SCHEMA
from server.domains.content import VOC_SOURCE_CATALOG
from server.domains.insights import insights_summary
from server.scheduler import _prepare_dashboard_summaries


class DailyWeeklySummariesTests(unittest.TestCase):
    def test_daily_generation_matches_page_scopes_and_survives_restart(self):
        with tempfile.TemporaryDirectory() as tmp, ExitStack() as stack:
            conn = stack.enter_context(closing(sqlite3.connect(Path(tmp) / "db", isolation_level=None)))
            conn.row_factory = sqlite3.Row
            conn.executescript(SCHEMA)
            conn.execute("INSERT INTO brands(id,name,created_at,updated_at) VALUES('b','Brand','','')")
            conn.execute("INSERT INTO settings(key,value,updated_at) VALUES('llm_api_key','test','')")
            for endpoint in ("insights.compare_strategy_summary", "insights.overview_summary",
                             "content.marketing_overview_summary", "hiring.analyze_hiring",
                             "web.analyze_snapshots", "creators.creators_report"):
                stack.enter_context(patch("server.domains." + endpoint, return_value={"mode": "ai"}))
            sleep = time.sleep
            stack.enter_context(patch("server.scheduler.time.sleep", side_effect=lambda _: sleep(.01)))
            stack.enter_context(patch("server.domains.insights._summary_records",
                                      return_value=[{"title": "Example", "platform": "reddit"}]))
            stack.enter_context(patch("server.domains.insights.build_overview_evidence", return_value={}))
            stack.enter_context(patch("server.domains.insights._market_module", return_value={}))
            marketing = stack.enter_context(patch("server.ai.summarize_records", return_value={"summary": "marketing"}))
            voice = stack.enter_context(patch("server.voice_insights.summarize_voice", return_value={"summary": "voice"}))
            sources = ",".join(source["key"] for source in VOC_SOURCE_CATALOG)

            for day, (start, end) in enumerate([("2026-11-23", "2026-11-29"), ("2026-11-24", "2026-11-30")], 1):
                with patch("server.domains.common.weekly_summary_window", return_value=(start, end)):
                    _prepare_dashboard_summaries(conn)
                    _prepare_dashboard_summaries(conn)
                self.assertEqual(4 * day, marketing.call_count)
                self.assertEqual(day, voice.call_count)
                # Synchronous cached-only reads bypass the in-process background job registry.
                params = dict(brand_id="b", start_date=start, end_date=end, conn=conn, cached_only=True)
                self.assertEqual("voice", insights_summary(**params, dimension="voc", sources=sources)["summary"])
                for channel in ("community", "social", "media", "creators"):
                    self.assertEqual("marketing", insights_summary(**params, dimension="marketing", channel=channel)["summary"])
                self.assertTrue(insights_summary(**params, dimension="voc", sources="manual_feedback")["cache_miss"])
                self.assertTrue(insights_summary(**{**params, "start_date": "2026-11-01"}, dimension="voc",
                                                 sources=sources)["cache_miss"])
