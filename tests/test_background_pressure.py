import sqlite3
import unittest
from contextlib import closing, nullcontext
from types import SimpleNamespace
from unittest.mock import call, patch

from server import background_pressure as pressure, scheduler
from server.db import INDEXES, SCHEMA
from server.domains.common import query_records
from server.domains.market_share import capture_market_share_snapshots


class PressureTests(unittest.TestCase):
    def test_optional_linux_metrics(self):
        with patch.object(pressure.Path, "read_text", side_effect=FileNotFoundError):
            self.assertFalse(pressure._overloaded())
        with patch.object(pressure.Path, "read_text", return_value="some avg10=?\nfull avg10=0.00"):
            self.assertFalse(pressure._overloaded())
        with patch.object(pressure.Path, "read_text", return_value="some avg10=26.1 avg60=1\nfull avg10=0"):
            self.assertTrue(pressure._overloaded())
        with patch.object(pressure, "_stalls", side_effect=lambda path: {"full": 6} if "memory" in path else {}):
            self.assertTrue(pressure._overloaded())

    def test_pending_work_waits_outside_slot_then_runs_once(self):
        spec = SimpleNamespace(id="feed", status="ready", collect=True, cadence="daily")
        conn = sqlite3.connect(":memory:")
        self.addCleanup(conn.close)
        conn.row_factory = sqlite3.Row
        conn.executescript(SCHEMA)
        conn.execute("INSERT INTO brands(id,name,created_at,updated_at) VALUES('a','A','','')")
        conn.commit()
        with (patch.object(scheduler, "REGISTRY", [spec]),
              patch.object(scheduler, "db", return_value=nullcontext(conn)),
              patch.object(scheduler, "run_collector") as run,
              patch.object(pressure, "_overloaded", side_effect=[True, True, False, False]),
              patch.object(pressure, "_recovery_until", 0),
              patch.object(pressure, "_next_start", 0),
              patch.object(pressure.time, "monotonic", return_value=100),
              patch.object(pressure.time, "sleep") as sleep):
            def check(_seconds):
                self.assertFalse(conn.in_transaction)
                self.assertTrue(scheduler.SCHEDULER_WORK_SLOT.acquire(blocking=False))
                scheduler.SCHEDULER_WORK_SLOT.release()
                if _seconds == 10:
                    run.assert_not_called()
            sleep.side_effect = check
            scheduler._run_due_collections()
            run.assert_called_once()
            pressure.wait_for_capacity()
            self.assertEqual([call(10), call(10), call(2)], sleep.call_args_list)


class RecordIOTests(unittest.TestCase):
    def setUp(self):
        self.conn = sqlite3.connect(":memory:")
        self.addCleanup(self.conn.close)
        self.conn.row_factory = sqlite3.Row
        self.conn.executescript(SCHEMA)
        self.conn.execute("INSERT INTO brands(id,name,created_at,updated_at) VALUES('a','Alpha','','')")

    def add(self, rid, when, region="US", platform="app_store", count=1):
        self.conn.execute("""
            INSERT INTO records(id,brand_id,source_id,external_id,data_type,dimension,channel,body,
                                platform,url,region,occurred_at,metrics_json,created_at)
            VALUES(?,'a','feed','duplicate','app_metric','platform','app','body',?,
                   'https://example.com/id123?id=test',?,?,json_object('rating_count',?), '')
        """, (rid, platform, region, when, count))

    def test_upgrade_preserves_duplicates_and_indexed_window_order(self):
        for n, value in enumerate([None, "2026-01-31", "2026-02-01", "2026-02-02T23:59:59Z",
                                   "2026-02-02T09:00:00+08:00", "2026-02-03"]):
            self.add(str(n), value)
        self.conn.executescript(INDEXES)
        self.conn.executescript(INDEXES)
        sql = "SELECT id FROM records WHERE source_id='feed' AND external_id='duplicate'"
        self.assertEqual(6, len(self.conn.execute(sql).fetchall()))
        self.assertIn("idx_records_dedupe", self.conn.execute("EXPLAIN QUERY PLAN " + sql).fetchone()[3])
        statements = []
        self.conn.set_trace_callback(statements.append)
        items = query_records(self.conn, dict(brand_id="a", start_date="2026-02-01", end_date="2026-02-02"))
        self.conn.set_trace_callback(None)
        self.assertEqual(["3", "4", "2"], [item["id"] for item in items])
        plan = list(self.conn.execute("EXPLAIN QUERY PLAN " + statements[0]))
        self.assertIn("idx_records_brand_day", plan[0][3])
        self.assertFalse(any("TEMP B-TREE" in step[3] for step in plan))

    def test_one_history_stream_per_brand_preserves_country_and_global_counts(self):
        self.conn.executescript(INDEXES)
        self.add("1", "2026-01-01", "US", count=100)
        self.add("2", "2026-01-02", "US", count=80)
        self.add("3", "2026-01-02", "jp", count=12)
        self.add("4", "2026-01-02", "DE", "google_play", count=32)
        self.add("5", "2026-01-02", "US", "google_play", count=33)
        self.add("6", "2026-01-03", "JP", count=500)
        statements = []
        self.conn.set_trace_callback(statements.append)
        self.assertEqual(4, capture_market_share_snapshots(self.conn, snapshot_date="2026-01-02"))
        self.conn.set_trace_callback(None)
        self.assertEqual(1, sum("raw_json" in s and "FROM records" in s for s in statements))
        self.assertEqual({"all": 125, "US": 80, "JP": 12, "DE": 0},
                         dict(self.conn.execute("SELECT country,app_reviews FROM market_share_snapshots")))
        self.assertEqual(0, capture_market_share_snapshots(self.conn, snapshot_date="2026-01-02"))
