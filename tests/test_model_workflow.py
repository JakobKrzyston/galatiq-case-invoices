"""Deterministic regression tests for extraction, critique and payment gates."""

from contextlib import closing
from http.client import IncompleteRead
from io import BytesIO
import json
import os
from pathlib import Path
import sqlite3
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from invoice_model import GrokModel, ModelError, OllamaModel
from main import process_invoice


INVOICES = Path(__file__).resolve().parents[1] / "data" / "invoices"
ACCEPT = {"verdict": "accept", "finding_id": ""}


def tool_call(*skus: str) -> dict:
    """Build a scripted read-only lookup for the specified SKUs."""
    return {"tool_calls": [{
        "function": {"name": "inventory_lookup", "arguments": {"skus": list(skus)}},
    }]}


def proposal(*skus: str, disposition: str = "approve") -> dict:
    """Build a scripted disposition with the given SKU citations."""
    return {"disposition": disposition, "finding_ids": [*(f"stock:{sku}" for sku in skus), "amount"]}


class ScriptedModel:
    """Return scripted chat responses and record the number of calls."""

    name = "scripted-test-model"

    def __init__(self, *responses: object) -> None:
        self.responses = iter(responses)
        self.calls = []

    def chat(self, messages: list[dict], **options: object) -> dict:
        """Return the next scripted response using the requested response format."""
        self.calls.append(options)
        response = next(self.responses)
        if callable(response):
            response = response()
        if "tools" in options:
            return response
        return {"content": json.dumps(response)}


def extracted_fields() -> dict:
    """Return the expected typed extraction from the INV-1012 fixture."""
    return {
        "vendor": {"value": "QuickShip Distributers", "line": 2},
        "invoice_id": {"value": "INV-1012", "line": 4},
        "due_date": {"value": "2026-02-25", "line": 6},
        "subtotal_cents": {"value": 950_000, "line": 16},
        "tax_cents": {"value": 47_500, "line": 17},
        "amount_cents": {"value": 997_500, "line": 18},
        "items": [
            {"sku": "WidgetA", "quantity": 12, "line": 12,
             "unit_price_cents": 25_000, "line_total_cents": 300_000},
            {"sku": "WidgetB", "quantity": 7, "line": 13,
             "unit_price_cents": 50_000, "line_total_cents": 350_000},
            {"sku": "GadgetX", "quantity": 4, "line": 14,
             "unit_price_cents": 75_000, "line_total_cents": 300_000},
        ],
        "ambiguity": "",
    }


class ModelWorkflowTest(unittest.TestCase):
    """Exercise model-dependent routes with predictable boundary responses."""

    def setUp(self) -> None:
        directory = TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.database = Path(directory.name) / "inventory.db"

    def payment_count(self) -> int:
        """Count mock payments created by this test."""
        if not self.database.exists():
            return 0
        with closing(sqlite3.connect(self.database)) as db:
            return db.execute("SELECT count(*) FROM payments").fetchone()[0]

    def assert_review(self, result: dict, code: str) -> None:
        """Check that the given reason stopped the workflow with zero payments."""
        self.assertEqual(result["disposition"], "review")
        self.assertIn(code, [reason["code"] for reason in result["reasons"]])
        self.assertNotIn("receipt", result)
        self.assertEqual(self.payment_count(), 0)

    def test_model_approval_cannot_override_stock_shortage(self) -> None:
        model = ScriptedModel(tool_call("GadgetX"), proposal("GadgetX"), ACCEPT)
        result = process_invoice(INVOICES / "invoice_1002.txt", self.database, model)
        self.assert_review(result, "insufficient_stock")
        self.assertIn(
            {"code": "insufficient_stock", "item": "GadgetX", "requested": 20, "available": 5},
            result["reasons"],
        )
        self.assertEqual(result["trace"]["approval"]["proposal"]["disposition"], "approve")

    def test_model_approval_cannot_override_amount_threshold(self) -> None:
        path = self.database.with_suffix(".txt")
        path.write_text(
            "INVOICE\nVendor: Widgets Inc.\nInvoice Number: INV-2002\nDate: 2026-01-15\n"
            "Due Date: 2026-02-01\nItems:\nWidgetA qty: 1 unit price: $10,000.01\n"
            "Total Amount: $10,000.01\nPayment Terms: Net 15\n"
        )
        model = ScriptedModel(tool_call("WidgetA"), proposal("WidgetA"), ACCEPT)
        result = process_invoice(path, self.database, model)
        self.assert_review(result, "amount_requires_review")
        self.assertEqual(
            result["trace"]["approval"]["inventory_findings"]["stock:WidgetA"]["code"],
            "stock_verified",
        )
        self.assertEqual(result["reasons"][0]["amount_cents"], 1_000_001)

    def test_partial_tool_call_cannot_hide_aggregated_or_unknown_skus(self) -> None:
        path = self.database.with_suffix(".txt")
        path.write_text(
            "INVOICE\nVendor: Widgets Inc.\nInvoice Number: INV-2004\nDate: 2026-01-15\n"
            "Due Date: 2026-02-01\nItems:\nWidgetA qty: 8 unit price: $1\n"
            "WidgetA qty: 8 unit price: $1\nUnknown qty: 1 unit price: $1\n"
            "Total Amount: $17\nPayment Terms: Net 15\n"
        )
        model = ScriptedModel(tool_call("WidgetA"))
        result = process_invoice(path, self.database, model)
        self.assert_review(result, "model_failure")
        self.assertEqual(result["reasons"][:2], [
            {"code": "insufficient_stock", "item": "WidgetA", "requested": 16, "available": 15},
            {"code": "unknown_item", "item": "Unknown", "requested": 1},
        ])
        self.assertEqual(len(model.calls), 1)

    def test_unresolved_critique_stops_after_one_revision_without_payment(self) -> None:
        original = proposal("WidgetA")
        critique = {"verdict": "missed_finding", "finding_id": "stock:WidgetB"}
        for revision, disposition in ((original, "review"), (proposal("WidgetA", "WidgetB"), "paid")):
            with self.subTest(disposition=disposition):
                model = ScriptedModel(tool_call("WidgetB", "WidgetA"), original, critique, revision)
                result = process_invoice(INVOICES / "invoice_1001.txt", self.database, model)
                trace = result["trace"]["approval"]
                self.assertEqual(trace["critique"], critique)
                self.assertEqual(trace["revision"], revision)
                self.assertEqual(len(model.calls), 4)
                if disposition == "review":
                    self.assert_review(result, "unresolved_critique")
                else:
                    self.assertEqual(result["disposition"], "paid")
                    self.assertEqual(result["receipt"]["amount_cents"], 500_000)
                    replay = process_invoice(INVOICES / "invoice_1001.txt", self.database, model)
                    self.assertEqual(replay["receipt"], result["receipt"])
                    self.assertEqual(self.payment_count(), 1)

    def test_inventory_changes_after_tool_call_prevent_payment(self) -> None:
        def change_stock() -> dict:
            with closing(sqlite3.connect(self.database)) as db, db:
                db.execute("UPDATE inventory SET stock = 0 WHERE item = 'WidgetB'")
            return ACCEPT

        model = ScriptedModel(tool_call("WidgetA", "WidgetB"), proposal("WidgetA", "WidgetB"), change_stock)
        result = process_invoice(INVOICES / "invoice_1001.txt", self.database, model)
        self.assert_review(result, "inventory_changed_during_approval")
        self.assertEqual(result["reasons"][0]["code"], "insufficient_stock")

    def test_model_failure_routes_stock_valid_invoice_to_review(self) -> None:
        def unavailable() -> None:
            raise ModelError("connection refused")

        model = ScriptedModel(unavailable)
        result = process_invoice(INVOICES / "invoice_1001.txt", self.database, model)
        self.assert_review(result, "model_failure")
        self.assertEqual(result["reasons"][0]["detail"], "connection refused")

    def test_truncated_ollama_response_returns_json_review(self) -> None:
        model = OllamaModel("qwen3:8b")
        with patch.object(model.opener, "open", side_effect=IncompleteRead(b'{"done":', 492)):
            result = process_invoice(INVOICES / "invoice_1001.txt", self.database, model)
        self.assert_review(result, "model_failure")
        self.assertIn("492 more expected", result["reasons"][0]["detail"])
        self.assertEqual(json.loads(json.dumps(result)), result)

    def test_pdf_correction_is_targeted_and_requires_source_support(self) -> None:
        # Use the fixture's extracted text to exercise correction without a PDF dependency.
        lines = [line.strip() for line in (INVOICES / "invoice_1012.txt").read_text().splitlines() if line.strip()]
        initial = extracted_fields()
        initial["amount_cents"] = {"value": 950_000, "line": 16}
        skus = ("WidgetA", "WidgetB", "GadgetX")
        for corrected, disposition in ((initial["amount_cents"], "review"),
                                       (extracted_fields()["amount_cents"], "paid")):
            with self.subTest(disposition=disposition):
                responses = [initial, {"amount_cents": corrected}]
                if disposition == "paid":
                    responses.extend([tool_call(*skus), proposal(*skus), ACCEPT])
                model = ScriptedModel(*responses)
                with patch("main.read_pdf", return_value=lines):
                    result = process_invoice(INVOICES / "invoice_1012.pdf", self.database, model)
                self.assertEqual(result["trace"]["extraction"]["correction"], {
                    "field": "amount_cents", "original": initial["amount_cents"], "replacement": corrected,
                    "evidence": [{"line": 18, "snippet": "TOTAL:        $9,975.00"}],
                })
                if disposition == "review":
                    self.assert_review(result, "invalid_invoice")
                    self.assertEqual(len(model.calls), 2)
                else:
                    self.assertEqual(result["disposition"], "paid")
                    self.assertEqual(result["receipt"]["amount_cents"], 997_500)
                    self.assertEqual(self.payment_count(), 1)

    def test_tabular_pdf_matches_source_and_rejects_an_unreconciled_total(self) -> None:
        lines = [
            "INVOICE", "Invoice Number: INV-1011", "Vendor: Summit Manufacturing Co.",
            "Date: 2026-01-20", "Due Date: 2026-02-20", "Item Qty Unit Price Amount",
            "WidgetA 6 $250.00 $1,500.00", "WidgetB 3 $500.00 $1,500.00", "Total: $3,000.00",
        ]
        fields = {
            "vendor": {"value": "Summit Manufacturing Co.", "line": 3},
            "invoice_id": {"value": "INV-1011", "line": 2},
            "due_date": {"value": "2026-02-20", "line": 5},
            "subtotal_cents": {"value": 300_000, "line": 9},
            "tax_cents": {"value": 0, "line": 9},
            "amount_cents": {"value": 300_000, "line": 9},
            "items": [
                {"sku": "WidgetA", "quantity": 6, "unit_price_cents": 25_000, "line_total_cents": 150_000, "line": 7},
                {"sku": "WidgetB", "quantity": 3, "unit_price_cents": 50_000, "line_total_cents": 150_000, "line": 8},
            ],
            "ambiguity": "",
        }
        path = INVOICES / "invoice_1011.pdf"
        model = ScriptedModel(fields, tool_call("WidgetA", "WidgetB"), proposal("WidgetA", "WidgetB"), ACCEPT)
        with patch("main.read_pdf", return_value=lines):
            result = process_invoice(path, self.database, model)
        self.assertEqual(result["receipt"]["amount_cents"], 300_000)
        self.assertEqual(result["trace"]["extraction"]["evidence"]["amount_cents"], [
            {"line": 9, "snippet": "Total: $3,000.00"},
        ])

        unused_model = ScriptedModel()
        with patch("main.read_pdf", return_value=[*lines[:-1], "Total: $3,001.00"]):
            result = process_invoice(path, self.database.with_suffix(".invalid.db"), unused_model)
        self.assertEqual(result["disposition"], "review")
        self.assertEqual(result["reasons"][0]["code"], "invalid_invoice")
        self.assertEqual(unused_model.calls, [])


class PdfReplayTest(unittest.TestCase):
    """Verify paid PDF identity across replay, vendor rename and concurrent approval."""

    def setUp(self) -> None:
        directory = TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.database = Path(directory.name) / "inventory.db"
        self.pdf = INVOICES / "invoice_1012.pdf"
        lines = (INVOICES / "invoice_1012.txt").read_text().splitlines()
        patcher = patch("main.read_pdf", return_value=[line.strip() for line in lines if line.strip()])
        patcher.start()
        self.addCleanup(patcher.stop)
        self.prior = self.database.with_suffix(".txt")
        self.prior.write_text(
            "INVOICE\nVendor: FastShip Ltd.\nInvoice Number: INV-1012\nDate: 2026-01-15\n"
            "Due Date: 2026-02-01\nItems:\nWidgetA qty: 1 unit price: $100\n"
            "Total Amount: $100\nPayment Terms: Net 15\n"
        )

    def _model(self, critique: object = ACCEPT) -> ScriptedModel:
        skus = ("WidgetA", "WidgetB", "GadgetX")
        return ScriptedModel(extracted_fields(), tool_call(*skus), proposal(*skus), critique)

    def _assert_changed(self, result: dict, original: dict) -> None:
        self.assertEqual(result["disposition"], "review")
        self.assertEqual(result["reasons"], [{"code": "changed_paid_invoice"}])
        self.assertEqual(result["original_receipt"], original["receipt"])
        self.assertNotIn("receipt", result)
        with closing(sqlite3.connect(self.database)) as db:
            self.assertEqual(db.execute("SELECT count(*) FROM payments").fetchone()[0], 1)

    def test_legacy_ledger_payment_to_former_vendor_blocks_pdf(self) -> None:
        # Seed the original schema to exercise the migration on a populated ledger.
        with closing(sqlite3.connect(self.database)) as db, db:
            db.execute("""CREATE TABLE payments (
                id INTEGER PRIMARY KEY, vendor TEXT NOT NULL, invoice_id TEXT NOT NULL,
                content_sha256 TEXT NOT NULL, amount_cents INTEGER NOT NULL CHECK (amount_cents > 0),
                UNIQUE (vendor, invoice_id)
            )""")
            db.execute("INSERT INTO payments VALUES (1, 'FASTSHIP LTD', 'INV-01012', 'legacy', 10000)")
        model = ScriptedModel()
        result = process_invoice(self.pdf, self.database, model)
        self._assert_changed(result, {"receipt": {
            "vendor": "FASTSHIP LTD", "amount_cents": 10_000, "receipt_id": "MOCK-000001", "currency": "USD",
        }})
        self.assertEqual(result["trace"]["former_vendor"]["snippet"], "(formerly FastShip Ltd.)")
        self.assertEqual(model.calls, [])

    def test_pdf_replay_skips_model_and_saved_alias_blocks_prior_vendor(self) -> None:
        original = process_invoice(self.pdf, self.database, self._model())
        self.assertEqual(original["disposition"], "paid")
        model = ScriptedModel()
        replay = process_invoice(self.pdf, self.database, model)
        self.assertEqual(replay["reasons"], [{"code": "existing_receipt"}])
        self.assertEqual(original["receipt"], replay["receipt"])
        self.assertEqual(model.calls, [])
        replay_without_model = process_invoice(self.pdf, self.database)
        self.assertEqual(replay_without_model["reasons"], replay["reasons"])
        self.assertEqual(replay_without_model["receipt"], original["receipt"])
        self._assert_changed(process_invoice(self.prior, self.database), original)

    def test_unpaid_pdf_requires_model(self) -> None:
        result = process_invoice(self.pdf, self.database)
        self.assertEqual(result["disposition"], "review")
        self.assertEqual(result["reasons"][0]["code"], "model_required")
        with closing(sqlite3.connect(self.database)) as db:
            self.assertEqual(db.execute("SELECT count(*) FROM payments").fetchone()[0], 0)

    def test_possible_rename_duplicate_goes_to_review_without_a_second_payment(self) -> None:
        for pdf_first in (False, True):
            with self.subTest(pdf_first=pdf_first):
                self.database = self.prior.with_suffix(f".{pdf_first}.db")
                lines = (INVOICES / "invoice_1012.txt").read_text().splitlines()
                newer = [
                    line.strip().replace("QuickShip Distributers", "NewShip Co")
                    .replace("FastShip Ltd.", "QuickShip Distributers")
                    for line in lines if line.strip()
                ]
                skus = ("WidgetA", "WidgetB", "GadgetX")
                fields = extracted_fields()
                fields["vendor"]["value"] = "NewShip Co"
                model = ScriptedModel(fields, tool_call(*skus), proposal(*skus), ACCEPT)
                with patch("main.read_pdf", return_value=newer):
                    if pdf_first:
                        original = process_invoice(self.pdf, self.database, model)
                        result = process_invoice(self.prior, self.database)
                    else:
                        original = process_invoice(self.prior, self.database)
                        result = process_invoice(self.pdf, self.database, model)
                self.assertEqual(original["disposition"], "paid")
                self.assertEqual(result["disposition"], "review")
                self.assertEqual(result["reasons"][0]["code"], "possible_vendor_rename_duplicate")
                self.assertNotIn("receipt", result)
                self.assertNotIn("original_receipt", result)
                with closing(sqlite3.connect(self.database)) as db:
                    self.assertEqual(db.execute("SELECT count(*) FROM payments").fetchone()[0], 1)

    def test_payment_to_former_vendor_during_approval_is_rechecked(self) -> None:
        def pay_prior_invoice() -> dict:
            prior = process_invoice(self.prior, self.database)
            self.assertEqual(prior["disposition"], "paid")
            return ACCEPT

        result = process_invoice(self.pdf, self.database, self._model(pay_prior_invoice))
        self._assert_changed(result, {"receipt": {
            "vendor": "FastShip Ltd.", "amount_cents": 10_000, "receipt_id": "MOCK-000001", "currency": "USD",
        }})


class GrokProviderTest(unittest.TestCase):
    """Exercise xAI request translation through the invoice workflow."""

    def test_grok_extraction_tool_exchange_and_approval(self) -> None:
        skus = ["WidgetA", "WidgetB", "GadgetX"]

        def response(*output: dict) -> BytesIO:
            return BytesIO(json.dumps({"status": "completed", "output": output}).encode())

        def message(value: dict) -> dict:
            return {"type": "message", "content": [{"type": "output_text", "text": json.dumps(value)}]}

        reasoning = {"type": "reasoning", "encrypted_content": "opaque", "summary": []}
        tool = {"type": "function_call", "call_id": "call-1", "name": "inventory_lookup",
                "arguments": json.dumps({"skus": skus})}
        responses = [
            response(message(extracted_fields())), response(reasoning, tool),
            response(message(proposal(*skus))), response(message(ACCEPT)),
        ]
        model = GrokModel("grok-4.7")
        lines = (INVOICES / "invoice_1012.txt").read_text().splitlines()
        with TemporaryDirectory() as directory, patch.dict(os.environ, {"XAI_API_KEY": "test-key"}):
            with patch("main.read_pdf", return_value=[line.strip() for line in lines if line.strip()]):
                with patch.object(model.opener, "open", side_effect=responses) as send:
                    result = process_invoice(INVOICES / "invoice_1012.pdf", Path(directory) / "db", model)

        self.assertEqual(result["receipt"]["amount_cents"], 997_500)
        requests = [call.args[0] for call in send.call_args_list]
        self.assertEqual(len(requests), 4)
        for request in requests:
            self.assertEqual(request.full_url, "https://api.x.ai/v1/responses")
            self.assertEqual(request.get_header("Authorization"), "Bearer test-key")
        extraction, lookup, approval, critique = [json.loads(request.data) for request in requests]
        for body in (extraction, lookup, approval, critique):
            self.assertFalse(body["store"])
            self.assertEqual(body["include"], ["reasoning.encrypted_content"])
        for body in (extraction, approval, critique):
            self.assertTrue(body["text"]["format"]["strict"])
        self.assertEqual(lookup["tool_choice"], "required")
        self.assertEqual(lookup["tools"][0]["name"], "inventory_lookup")
        self.assertEqual(approval["tool_choice"], "none")
        self.assertEqual(approval["input"][1:3], [reasoning, tool])
        tool_result = approval["input"][3]
        self.assertEqual(tool_result["type"], "function_call_output")
        self.assertEqual(tool_result["call_id"], tool["call_id"])
        self.assertEqual(json.loads(tool_result["output"])["stock:GadgetX"]["available"], 5)
        self.assertNotIn("opaque", json.dumps(result))

    def test_grok_without_key_routes_to_review_without_request(self) -> None:
        model = GrokModel("grok-4.7")
        with TemporaryDirectory() as directory, patch.dict(os.environ, {"XAI_API_KEY": ""}):
            with patch.object(model.opener, "open") as send:
                result = process_invoice(INVOICES / "invoice_1001.txt", Path(directory) / "db", model)
        send.assert_not_called()
        self.assertEqual(result["disposition"], "review")
        self.assertEqual(result["reasons"][0]["code"], "model_failure")
        self.assertIn("XAI_API_KEY", result["reasons"][0]["detail"])
