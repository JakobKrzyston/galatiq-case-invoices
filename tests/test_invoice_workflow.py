from contextlib import closing
import json
from pathlib import Path
import sqlite3
import subprocess
import sys
from tempfile import TemporaryDirectory
import unittest


ROOT = Path(__file__).resolve().parents[1]


class InvoiceWorkflowTest(unittest.TestCase):
    def setUp(self):
        directory = TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.database = Path(directory.name) / "inventory.db"

    def run_invoice(self, number):
        run = subprocess.run(
            [
                sys.executable,
                "main.py",
                f"--invoice_path=data/invoices/invoice_{number}.txt",
                f"--db_path={self.database}",
            ],
            cwd=ROOT,
            capture_output=True,
            text=True,
            check=True,
        )
        return json.loads(run.stdout)

    def payments_for(self, invoice_id):
        with closing(sqlite3.connect(self.database)) as db:
            return db.execute(
                "SELECT amount_cents FROM payments WHERE invoice_id = ?", (invoice_id,)
            ).fetchall()

    def test_inv_1001_creates_one_5000_usd_receipt(self):
        result = self.run_invoice(1001)

        self.assertEqual(result["invoice_id"], "INV-1001")
        self.assertEqual(result["disposition"], "paid")
        self.assertEqual(result["reasons"], [{"code": "approved_for_mock_payment"}])
        self.assertTrue(result["receipt"]["receipt_id"])
        self.assertEqual(result["receipt"]["amount_cents"], 500_000)
        self.assertEqual(result["receipt"]["currency"], "USD")
        self.assertEqual(self.payments_for("INV-1001"), [(500_000,)])

    def test_inv_1001_replay_returns_the_original_receipt_without_a_second_payment(self):
        first = self.run_invoice(1001)
        replay = self.run_invoice(1001)

        self.assertEqual(replay["disposition"], "paid")
        self.assertEqual(replay["reasons"], [{"code": "existing_receipt"}])
        self.assertEqual(replay["receipt"], first["receipt"])
        self.assertEqual(self.payments_for("INV-1001"), [(500_000,)])

    def test_inv_1002_reports_the_stock_shortage_and_creates_no_payment(self):
        result = self.run_invoice(1002)

        self.assertEqual(result["invoice_id"], "INV-1002")
        self.assertEqual(result["disposition"], "review")
        self.assertIn(
            {"code": "insufficient_stock", "item": "GadgetX", "requested": 20, "available": 5},
            result["reasons"],
        )
        self.assertNotIn("receipt", result)
        self.assertEqual(self.payments_for("INV-1002"), [])
