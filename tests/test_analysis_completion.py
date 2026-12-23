import asyncio
import sqlite3
import tempfile
import threading
import unittest
from pathlib import Path

from server import analysis_jobs, ai
from server.db import SCHEMA
from server.domains.content import _MARKETING_REPORT_PREFIX, marketing_overview_summary


class CompletionTests(unittest.IsolatedAsyncioTestCase):
    async def test_saved_report_identifies_its_run_after_the_job_table_is_lost(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "monitor.db"
            conn = sqlite3.connect(path, isolation_level=None)
            conn.row_factory = sqlite3.Row
            conn.executescript(SCHEMA)
            key = _MARKETING_REPORT_PREFIX + "b|2026-11-24|2026-11-29"
            def work(worker):
                report = {"mode": "ai", "summary": "本次报告"}
                ai.put_cached_summary(worker, key, report)
                return report
            try:
                run = analysis_jobs.analysis_job(conn, key, work)["generation"]["run_id"]
                await asyncio.wait_for(analysis_jobs.wait_for_analysis(run), 2)
                with analysis_jobs._LOCK:
                    analysis_jobs._JOBS.pop((str(path), key))
                saved = marketing_overview_summary("b", start_date="2026-11-24", end_date="2026-11-29",
                                                   conn=conn, background=True, cached_only=True)
                self.assertEqual((run, "本次报告", True), (saved["analysis_run_id"], saved["summary"], saved["cached"]))
                self.assertNotIn("generation", saved)
            finally:
                conn.close()

    async def test_waiters_only_wake_for_their_run_and_read_the_published_result(self):
        with tempfile.TemporaryDirectory() as directory:
            conn = sqlite3.connect(Path(directory) / "monitor.db")
            releases = [threading.Event(), threading.Event()]

            def generate(release):
                def work(_):
                    if not release.wait(5):
                        raise RuntimeError("worker timed out")
                    return {"trace": ai.analysis_trace.get()}
                return work

            try:
                ids = [analysis_jobs.analysis_job(conn, str(i), generate(release))["generation"]["run_id"]
                       for i, release in enumerate(releases)]
                first, second, leaving = [
                    asyncio.create_task(analysis_jobs.wait_for_analysis(run_id)) for run_id in (*ids, ids[0])
                ]
                await asyncio.sleep(0)
                leaving.cancel()
                with self.assertRaises(asyncio.CancelledError):
                    await leaving
                releases[0].set()
                self.assertEqual({"settled": True}, await asyncio.wait_for(first, 2))
                self.assertFalse(second.done())
                result = analysis_jobs.analysis_job(conn, "0", start=False)
                self.assertEqual("completed", result["generation"]["status"])
                self.assertEqual(ids[0], result["trace"])
                self.assertEqual({"settled": True}, await analysis_jobs.wait_for_analysis(ids[0]))
                releases[1].set()
                self.assertEqual({"settled": True}, await asyncio.wait_for(second, 2))
            finally:
                for release in releases:
                    release.set()
                conn.close()
