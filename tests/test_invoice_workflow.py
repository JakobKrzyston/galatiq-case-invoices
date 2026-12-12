from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from hashlib import sha256
import json
from pathlib import Path
import sqlite3
import subprocess
import sys
from tempfile import TemporaryDirectory
import unittest


ROOT = Path(__file__).resolve().parents[1]
INVOICES = ROOT / "data" / "invoices"


class InvoiceWorkflowTest(unittest.TestCase):
    def setUp(self):
        directory = TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.database = Path(directory.name) / "inventory.db"

    def run_invoice(self, number):
        return self.run_path(INVOICES / f"invoice_{number}.txt")

    def run_path(self, path, db_path=None, exit_code=0):
        run = subprocess.run(
            [
                sys.executable,
                "main.py",
                f"--invoice_path={path}",
                f"--db_path={db_path or self.database}",
            ],
            cwd=ROOT,
            capture_output=True,
            text=True,
        )
        self.assertEqual(run.returncode, exit_code, run.stderr)
        self.assertEqual(run.stderr, "")
        return json.loads(run.stdout)

    def write_invoice(self, text):
        path = self.database.parent / "variant.txt"
        path.write_bytes(text.encode("utf-8"))
        return path

    def payment_count(self):
        with closing(sqlite3.connect(self.database)) as db:
            return db.execute("SELECT count(*) FROM payments").fetchone()[0]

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

    def test_inv_1004_json_payment_replay_and_revision_share_one_ledger_row(self):
        original_path = INVOICES / "invoice_1004.json"
        first = self.run_path(original_path)
        replay = self.run_path(original_path)
        revised = self.run_path(INVOICES / "invoice_1004_revised.json")

        self.assertEqual(first["reasons"], [{"code": "approved_for_mock_payment"}])
        self.assertEqual(first["receipt"]["amount_cents"], 189_000)
        self.assertEqual(replay["reasons"], [{"code": "existing_receipt"}])
        self.assertEqual(replay["receipt"], first["receipt"])
        self.assertEqual(revised["disposition"], "review")
        self.assertEqual(revised["reasons"], [{"code": "changed_paid_invoice"}])
        self.assertEqual(revised["original_receipt"], first["receipt"])
        self.assertEqual(revised["invoice"]["amount_cents"], 594_000)
        self.assertEqual(revised["invoice"]["items"]["GadgetX"], 5)
        self.assertNotIn("receipt", revised)
        self.assertEqual(self.payments_for("INV-1004"), [(189_000,)])

    def test_both_csv_layouts_validate_and_replay(self):
        for number, amount in ((1006, 275_000), (1015, 650_000)):
            with self.subTest(number=number):
                path = INVOICES / f"invoice_{number}.csv"
                first = self.run_path(path)
                self.assertEqual(first["receipt"]["amount_cents"], amount)
                self.assertTrue(all(item["code"] == "stock_verified" for item in first["inventory"].values()))
                replay = self.run_path(path)
                self.assertEqual(replay["reasons"], [{"code": "existing_receipt"}])
                self.assertEqual(replay["receipt"], first["receipt"])
        self.assertEqual(self.payment_count(), 2)

    def test_csv_rejects_inconsistent_totals_and_mixed_headers(self):
        stock_csv = (INVOICES / "invoice_1007.csv").read_text()
        path = self.database.with_suffix(".csv")
        for text in (
            stock_csv,
            (INVOICES / "invoice_1015.csv").read_text().replace("Reliable Components Inc.", "Other Vendor", 1),
        ):
            with self.subTest(text=text.splitlines()[1]):
                path.write_text(text)
                result = self.run_path(path)
                self.assertEqual(result["disposition"], "review")
                self.assertEqual(result["reasons"][0]["code"], "invalid_invoice")
        path.write_text(stock_csv.replace("15525.00", "15635.00"))
        result = self.run_path(path)
        self.assertEqual(
            [reason["code"] for reason in result["reasons"]],
            ["insufficient_stock", "insufficient_stock", "amount_requires_review"],
        )
        self.assertEqual(self.payment_count(), 0)

    def test_additional_text_layouts_validate_inventory(self):
        unknown = self.run_invoice(1008)
        self.assertEqual(unknown["disposition"], "review")
        self.assertEqual(
            {(reason["code"], reason["item"]) for reason in unknown["reasons"]},
            {("unknown_item", "SuperGizmo"), ("unknown_item", "MegaSprocket")},
        )
        self.assertEqual(self.run_invoice(1011)["receipt"]["amount_cents"], 300_000)
        consolidated = self.run_invoice(1010)
        self.assertEqual(consolidated["receipt"]["amount_cents"], 718_500)
        self.assertEqual(consolidated["inventory"]["stock:WidgetA"]["requested"], 12)

    def test_json_review_for_ambiguous_or_invalid_payment_fields(self):
        original = (INVOICES / "invoice_1004.json").read_text()
        path = self.database.with_suffix(".json")
        for before, after in (
            ('"total": 1890.00', '"total": 1890.00, "total": 1891.00'),
            ('"quantity": 3', '"quantity": true'),
            ('"tax_rate": 0.08', '"tax_rate": 0.09'),
            ('"currency": "USD"', '"currency": "EUR"'),
            ('"total": 1890.00', '"total": 1890.001'),
        ):
            with self.subTest(after=after):
                path.write_text(original.replace(before, after))
                result = self.run_path(path)
                self.assertEqual(result["disposition"], "review")
                self.assertEqual(result["reasons"][0]["code"], "invalid_invoice")
                self.assertNotIn("receipt", result)
        self.assertEqual(self.payment_count(), 0)

    def test_variants_of_a_paid_identity_cannot_create_another_payment(self):
        original = self.run_invoice(1001)["receipt"]
        text = (INVOICES / "invoice_1001.txt").read_text()
        for before, after in (
            ("Widgets Inc.", "WIDGETS INC."),
            ("Widgets Inc.", "Widgets Inc"),
            ("INV-1001", "INV-01001"),
        ):
            with self.subTest(after=after):
                result = self.run_path(self.write_invoice(text.replace(before, after)))
                self.assertEqual(result["invoice_id"], "INV-1001")
                self.assertEqual(result["disposition"], "review")
                self.assertEqual(result["original_receipt"], original)
                self.assertNotIn("receipt", result)
                self.assertEqual(self.payment_count(), 1)

    def test_changed_paid_invoice_reports_original_receipt_separately(self):
        original = self.run_invoice(1001)["receipt"]
        text = (INVOICES / "invoice_1001.txt").read_text()
        revised = text.replace("$250.00", "$350.00").replace("$5,000.00", "$6,000.00")

        result = self.run_path(self.write_invoice(revised))

        self.assertEqual(result["disposition"], "review")
        self.assertEqual(result["reasons"], [{"code": "changed_paid_invoice"}])
        self.assertNotIn("receipt", result)
        self.assertEqual(result["original_receipt"], original)
        self.assertEqual(self.payments_for("INV-1001"), [(500_000,)])

    def test_changed_unpaid_invoice_stays_on_hold_after_a_stock_shortage(self):
        first = self.run_invoice(1002)
        self.assertEqual(first["reasons"][0]["code"], "insufficient_stock")
        text = (INVOICES / "invoice_1002.txt").read_text()
        revision = text.replace("qty 20", "qty 2").replace("$15,000.00", "$1,500.00")
        result = self.run_path(self.write_invoice(revision))
        self.assertEqual(result["disposition"], "review")
        self.assertEqual(result["reasons"][0]["code"], "changed_unpaid_invoice")
        self.assertEqual(result["invoice"]["amount_cents"], 150_000)
        self.assertEqual(self.payment_count(), 0)

    def test_whitespace_only_resend_returns_the_original_receipt(self):
        original = self.run_invoice(1001)["receipt"]
        text = (INVOICES / "invoice_1001.txt").read_text()
        text = text.replace("Vendor: Widgets Inc.", "Vendor:   Widgets Inc.")
        windows_text = "".join(f"{line}   \r\n" for line in text.splitlines())

        result = self.run_path(self.write_invoice(windows_text))

        self.assertEqual(result["disposition"], "paid")
        self.assertEqual(result["reasons"], [{"code": "existing_receipt"}])
        self.assertEqual(result["receipt"], original)
        self.assertEqual(self.payment_count(), 1)

    def test_older_receipt_is_preserved_and_can_be_replayed(self):
        path = INVOICES / "invoice_1001.txt"
        original = self.run_path(path)["receipt"]
        with closing(sqlite3.connect(self.database)) as db, db:
            db.execute(
                "UPDATE payments SET content_sha256 = ?",
                (sha256(path.read_bytes()).hexdigest(),),
            )

        variant = self.write_invoice(path.read_text().replace("INV-1001", "INV-01001"))
        self.assertEqual(self.run_path(variant)["original_receipt"], original)
        self.assertEqual(self.run_path(path)["receipt"], original)
        reformatted = self.write_invoice(path.read_text().replace("\n", "\r\n"))
        self.assertEqual(self.run_path(reformatted)["receipt"], original)
        self.assertEqual(self.payment_count(), 1)

    def test_approval_amount_boundaries(self):
        for number, amount, disposition in (
            (2001, "10,000.00", "paid"),
            (2002, "10,000.01", "review"),
            (2003, "0.00", "review"),
        ):
            with self.subTest(amount=amount):
                path = self.write_invoice(
                    "INVOICE\nVendor: Widgets Inc.\n"
                    f"Invoice Number: INV-{number}\n"
                    "Date: 2026-01-15\nDue Date: 2026-02-01\n"
                    f"Items:\nWidgetA qty: 1 unit price: ${amount}\n"
                    f"Total Amount: ${amount}\nPayment Terms: Net 15\n"
                )
                result = self.run_path(path)
                self.assertEqual(result["disposition"], disposition)
                if disposition == "review":
                    self.assertEqual(result["reasons"][0]["code"], "amount_requires_review")
                    self.assertEqual(self.payments_for(f"INV-{number}"), [])
                    self.assertEqual(result["inventory"]["stock:WidgetA"]["code"], "stock_verified")
                else:
                    self.assertEqual(self.payments_for(f"INV-{number}"), [(1_000_000,)])

    def test_concurrent_resends_share_one_payment(self):
        with ThreadPoolExecutor(max_workers=8) as executor:
            results = list(executor.map(self.run_invoice, [1001] * 8))

        self.assertTrue(all(result["disposition"] == "paid" for result in results))
        self.assertTrue(all(result["receipt"] == results[0]["receipt"] for result in results))
        reason_codes = [result["reasons"][0]["code"] for result in results]
        self.assertCountEqual(reason_codes, ["approved_for_mock_payment"] + ["existing_receipt"] * 7)
        self.assertEqual(self.payment_count(), 1)

    def test_stock_and_amount_reasons_are_both_reported(self):
        result = self.run_invoice(1002)

        self.assertEqual(
            [reason["code"] for reason in result["reasons"]],
            ["insufficient_stock", "amount_requires_review"],
        )

    def test_bad_database_path_returns_a_json_error(self):
        path = self.database.parent / "missing" / "inventory.db"
        result = self.run_path(INVOICES / "invoice_1001.txt", db_path=path, exit_code=1)
        self.assert_database_error(result)

    def test_incompatible_inventory_schema_returns_a_json_error(self):
        with closing(sqlite3.connect(self.database)) as db, db:
            db.execute("CREATE TABLE inventory (item TEXT, stock INTEGER)")

        result = self.run_path(INVOICES / "invoice_1001.txt", exit_code=1)
        self.assert_database_error(result)

    def test_locked_database_returns_a_json_error(self):
        with closing(sqlite3.connect(self.database)) as db:
            db.execute("BEGIN IMMEDIATE")
            result = self.run_path(INVOICES / "invoice_1001.txt", exit_code=1)

        self.assert_database_error(result)
        self.assertEqual(self.run_invoice(1001)["disposition"], "paid")
        self.assertEqual(self.payment_count(), 1)

    def assert_database_error(self, result):
        self.assertEqual(result["invoice_id"], "INV-1001")
        self.assertEqual(result["disposition"], "error")
        self.assertEqual(result["reasons"][0]["code"], "database_error")
        self.assertNotIn("receipt", result)
