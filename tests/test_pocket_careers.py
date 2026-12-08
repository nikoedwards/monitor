import json
import sqlite3
import unittest
from unittest.mock import patch

from server.connectors.hiring.ashby import BOARD_URL, seed_pocket_careers
from server.connectors.hiring.runner import run_hiring_collection
from server.db import SCHEMA


class PocketCareersTests(unittest.TestCase):
    def setUp(self):
        self.conn = sqlite3.connect(":memory:")
        self.addCleanup(self.conn.close)
        self.conn.row_factory = sqlite3.Row
        self.conn.executescript(SCHEMA)
        self.conn.execute("INSERT INTO brands(id,name,slug,created_at,updated_at) VALUES('p','Pocket','heypocket','t','t')")
        seed_pocket_careers(self.conn)
        seed_pocket_careers(self.conn)
        self.job = dict(jobUrl=BOARD_URL + "/eng", title="Engineer", isListed=True, descriptionPlain="ABC")

    def collect(self, *jobs):
        with patch("server.connectors.hiring.ashby.fetch_json", return_value={"jobs": list(jobs)}):
            return run_hiring_collection(self.conn, {"id": "p"})

    def test_daily_monitor_and_job_lifecycle(self):
        self.assertEqual(self.conn.execute("SELECT count(*) FROM web_monitors WHERE status='active' AND snapshot_interval_minutes=1440").fetchone()[0], 1)
        self.assertEqual(self.collect(self.job, {"isListed": False})["captured"], 1)
        self.assertEqual(self.collect({"isListed": True})["errors"], 1)
        self.assertEqual(self.conn.execute("SELECT status FROM job_postings").fetchone()[0], "open")
        self.job["descriptionPlain"] = "XYZ"
        self.assertEqual(self.collect(self.job)["changed"], 1)
        self.assertEqual(self.collect(self.job)["changed"], 0)
        changes = json.loads(self.conn.execute("SELECT changes_json FROM job_snapshots").fetchone()[0])
        self.assertEqual(changes, [{"field": "JD 正文", "from": "ABC", "to": "XYZ"}])
        self.assertEqual(self.collect()["closed"], 1)
        self.assertEqual(self.collect(self.job)["changed"], 1)
        self.assertEqual(self.conn.execute("SELECT count(*) FROM job_postings WHERE status='open'").fetchone()[0], 1)
