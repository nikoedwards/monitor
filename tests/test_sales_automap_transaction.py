import sqlite3
import unittest
from unittest.mock import patch

from server.db import SCHEMA
from server.domains import sales


class AutomapWriteTests(unittest.TestCase):
    def setUp(self):
        self.conn = sqlite3.connect(":memory:", isolation_level=None)
        self.addCleanup(self.conn.close)
        self.conn.row_factory = sqlite3.Row
        self.conn.executescript(SCHEMA)
        self.conn.execute("INSERT INTO products (id,brand_id,name,created_at,updated_at) VALUES ('p','b','Recorder','now','now')")
        for listing in ("one", "two"):
            self.conn.execute("INSERT INTO sales_listings (id,brand_id,channel,created_at,updated_at) VALUES (?,'b','dtc','now','now')", (listing,))
            self.conn.execute("INSERT INTO sales_metrics (id,link_id,brand_id,channel,snapshot_date,created_at) VALUES (?,?,'b','dtc','today','now')", (listing, listing))

    def generate(self, before_return=None):
        def model(conn, listings, products):
            if before_return:
                before_return(conn)
            return [dict(listing_id=item["id"], product_id="p", applied=True) for item in listings]
        with patch.object(sales.ai, "is_configured", return_value=True), patch.object(sales.ai, "automap_listings", side_effect=model):
            return sales.automap_listings("b", conn=self.conn)

    def test_other_mapping_keeps_subscription_revenue_in_channel_total(self):
        self.conn.execute("UPDATE sales_metrics SET snapshot_date='2026-12-06', "
                          "revenue_est=CASE WHEN id='one' THEN 1000 ELSE 200 END")
        for listing, target in (("one", "p"), ("two", sales.OTHER_PRODUCT_ID)):
            sales.update_listing(listing, sales.SalesListingUpdate(product_id=target), self.conn)
        summary = sales.sales_summary(brand_id="b", end_date="2026-12-06", conn=self.conn)
        self.assertEqual(1200, summary["total_revenue"])
        self.assertEqual({"Recorder": 1000, "其他": 200},
                         {r["product_name"]: r["revenue"] for r in summary["by_product"]})
        self.assertEqual(0, self.generate()["candidates"])
        other = sales.list_listings("b", product_id=sales.OTHER_PRODUCT_ID, conn=self.conn)
        self.assertEqual(["two"], [row["id"] for row in other["listings"]])
        sales.update_listing("two", sales.SalesListingUpdate(product_id=None), self.conn)
        self.assertEqual(1, self.generate()["mapped"])

    def test_error_rolls_back_the_batch_and_preserves_the_outer_transaction(self):
        self.conn.execute("BEGIN")
        self.conn.execute("UPDATE sales_listings SET title='outer edit' WHERE id='one'")
        self.conn.execute("CREATE TRIGGER reject_mapping BEFORE UPDATE ON sales_metrics "
                          "WHEN NEW.id='two' BEGIN SELECT RAISE(ABORT, 'test failure'); END")
        with self.assertRaises(sqlite3.IntegrityError):
            self.generate()
        self.assertTrue(self.conn.in_transaction)
        self.assertEqual("outer edit", self.conn.execute("SELECT title FROM sales_listings WHERE id='one'").fetchone()[0])
        for table in ("sales_listings", "sales_metrics"):
            self.assertEqual(0, self.conn.execute(f"SELECT count(product_id) FROM {table}").fetchone()[0])

    def test_manual_assignment_while_model_is_running_is_preserved(self):
        def manual_change(conn):
            conn.execute("UPDATE sales_listings SET product_id='manual' WHERE id='two'")
            conn.execute("UPDATE sales_metrics SET product_id='manual' WHERE link_id='two'")
        result = self.generate(manual_change)
        self.assertEqual(1, result["mapped"])
        skipped = next(row for row in result["results"] if row["listing_id"] == "two")
        self.assertFalse(skipped["applied"])
        for table in ("sales_listings", "sales_metrics"):
            self.assertEqual(["p", "manual"], [row[0] for row in self.conn.execute(f"SELECT product_id FROM {table} ORDER BY id")])
