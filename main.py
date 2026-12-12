"""Local invoice approval and mock payment."""

import argparse
from collections import Counter
from contextlib import closing
from datetime import date
from hashlib import sha256
import json
from pathlib import Path
import re
import sqlite3
from typing import Callable, Optional
from unicodedata import category

from invoice_json import parse_json_invoice, read_json
from invoice_model import GrokModel, Model, ModelError, OllamaModel, approval
from invoice_pdf import extract, read_pdf, source_fields


INVENTORY = (("WidgetA", 15), ("WidgetB", 10), ("GadgetX", 5), ("FakeItem", 0))
APPROVAL_LIMIT_CENTS = 1_000_000
VENDOR = r"(?:Vendor|Vndr): (?P<vendor>[^\n]+)"
INVOICE_NUMBER = r"(?:Invoice Number:|Inv #:) (?:INV-)?(?P<number>[0-9]+)"
USD = r"\$(?:[0-9]{1,3}(?:,[0-9]{3})+|[0-9]+)(?:\.[0-9]{2})?"
TEXT_INVOICE = re.compile(
    rf"INVOI?CE\n{VENDOR}\n{INVOICE_NUMBER}\n"
    rf"(?:Date|Dt): [^\n]+\n(?:Due Date|Due Dt): (?P<due_date>[0-9]{{4}}-[0-9]{{2}}-[0-9]{{2}})\n"
    rf"(?:Items|Itms):\n(?P<items>.+?)\n"
    rf"(?:Subtotal: (?P<subtotal>{USD})\nTax \(0%\): \$0\.00\n)?"
    rf"(?:Total Amount|Amt): (?P<total>{USD})\n"
    rf"(?:Payment Terms|Pymnt Terms): [^\n]+",
    re.DOTALL,
)
LINE_ITEM = re.compile(
    rf"(?P<item>\w+) +qty:? +(?P<quantity>[0-9]+) +"
    rf"(?:unit price: +(?P<unit_price>{USD})|@ +(?P<each>{USD}) +ea)"
)


def cents(amount):
    dollars, _, fraction = amount[1:].replace(",", "").partition(".")
    return int(dollars) * 100 + int(fraction or "0")


def parse_invoice(text):
    match = TEXT_INVOICE.fullmatch(text)
    if match is None:
        raise ValueError("Expected a supported text layout with all invoice fields.")

    due_date = date.fromisoformat(match["due_date"]).isoformat()
    quantities = Counter()
    line_total = 0
    for line in match["items"].splitlines():
        item = LINE_ITEM.fullmatch(line)
        if item is None:
            raise ValueError("Every item must have a quantity and a USD unit price.")
        quantity = int(item["quantity"])
        if quantity <= 0:
            raise ValueError("Every item quantity must be positive.")
        quantities[item["item"]] += quantity
        line_total += quantity * cents(item["unit_price"] or item["each"])

    amount_cents = cents(match["total"])
    if amount_cents != line_total or (
        match["subtotal"] is not None and cents(match["subtotal"]) != line_total
    ):
        raise ValueError("Invoice amounts do not match the sum of the line items.")
    return {
        "vendor": match["vendor"],
        "due_date": due_date,
        "amount_cents": amount_cents,
        "items": dict(quantities),
    }


def initialize_database(db: sqlite3.Connection) -> None:
    """Seed inventory and prepare the mock payment ledger on the given connection."""
    db.execute("CREATE TABLE IF NOT EXISTS inventory (item TEXT PRIMARY KEY, stock INTEGER)")
    db.executemany(
        "INSERT INTO inventory (item, stock) VALUES (?, ?) ON CONFLICT(item) DO NOTHING",
        INVENTORY,
    )
    db.execute("""
        CREATE TABLE IF NOT EXISTS payments (
            id INTEGER PRIMARY KEY,
            vendor TEXT NOT NULL,
            former_vendor TEXT,
            invoice_id TEXT NOT NULL,
            content_sha256 TEXT NOT NULL,
            amount_cents INTEGER NOT NULL CHECK (amount_cents > 0),
            UNIQUE (vendor, invoice_id)
        )
    """)
    columns = {column[1] for column in db.execute("PRAGMA table_info(payments)")}
    if "former_vendor" not in columns:
        db.execute("ALTER TABLE payments ADD COLUMN former_vendor TEXT")


def inventory_findings(db: sqlite3.Connection, items: dict[str, int]) -> dict[str, dict]:
    """Return a stock finding for every SKU and aggregated quantity on the connection."""
    findings = {}
    for item, requested in items.items():
        row = db.execute("SELECT stock FROM inventory WHERE item = ?", (item,)).fetchone()
        if row is None:
            code = "unknown_item"
        elif not isinstance(row["stock"], int):
            code = "unknown_stock"
        else:
            code = "insufficient_stock" if requested > row["stock"] else "stock_verified"
        finding = {"code": code, "item": item, "requested": requested}
        if code in ("stock_verified", "insufficient_stock"):
            finding["available"] = row["stock"]
        findings[f"stock:{item}"] = finding
    return findings


def policy_issues(invoice: dict, inventory: dict[str, dict]) -> list[dict]:
    """Return stock and amount reasons that block the validated invoice."""
    issues = [finding for finding in inventory.values() if finding["code"] != "stock_verified"]
    amount = invoice["amount_cents"]
    if not 0 < amount <= APPROVAL_LIMIT_CENTS:
        issues.append({
            "code": "amount_requires_review",
            "amount_cents": amount,
            "approval_limit_cents": APPROVAL_LIMIT_CENTS,
        })
    return issues


def receipt(payment_id, vendor, amount_cents):
    return {
        "receipt_id": f"MOCK-{payment_id:06d}",
        "vendor": vendor,
        "amount_cents": amount_cents,
        "currency": "USD",
    }


def vendor_key(vendor):
    letters_and_spaces = "".join(
        char for char in vendor.casefold() if not category(char).startswith("P")
    )
    return " ".join(letters_and_spaces.split())


def invoice_key(invoice_id):
    return "INV-" + (invoice_id[4:].lstrip("0") or "0")


def process_invoice(invoice_path: Path, db_path: Path, model: Optional[Model] = None) -> dict:
    """Process the file against the SQLite ledger and return its JSON disposition.

    Args:
        invoice_path: Supported TXT, JSON, or PDF invoice path.
        db_path: SQLite inventory and mock payment ledger.
        model: Optional local chat adapter, required to process an unpaid PDF.
    """
    result = {"invoice_id": None, "disposition": "review", "reasons": []}
    suffix = invoice_path.suffix.lower()
    if suffix not in (".txt", ".pdf", ".json"):
        result["reasons"] = [{"code": "unsupported_format"}]
        return result
    if model is not None:
        result["trace"] = {"model": model.name}
    try:
        contents = invoice_path.read_bytes()
        if suffix == ".pdf":
            lines = read_pdf(contents)
        else:
            text = contents.decode("utf-8-sig")
    except (OSError, ValueError) as error:
        result["reasons"] = [{"code": "unreadable_invoice", "detail": str(error)}]
        return result

    raw_hash = sha256(contents).hexdigest()
    former_vendor = None
    if suffix == ".pdf":
        try:
            expected, former = source_fields(lines)
        except ValueError as error:
            result["reasons"] = [{"code": "invalid_invoice", "detail": str(error)}]
            return result
        result["invoice_id"] = expected["invoice_id"]["value"]
        vendor = expected["vendor"]["value"]
        if former is not None:
            former_vendor = former["value"]
            result.setdefault("trace", {})["former_vendor"] = {**former, "snippet": lines[former["line"] - 1]}
        content_hash = f"pdf:{raw_hash}"
        legacy_hash = None

        def load_pdf() -> dict:
            assert model is not None
            return extract(model, lines, expected, result["trace"].setdefault("extraction", {}))

        load_invoice = load_pdf if model is not None else None
    elif suffix == ".json":
        try:
            document = read_json(text)
        except ValueError as error:
            result["reasons"] = [{"code": "invalid_invoice", "detail": str(error)}]
            return result
        number = document.get("invoice_number")
        if isinstance(number, str) and re.fullmatch(r"INV-[0-9]+", number):
            result["invoice_id"] = invoice_key(number)
        vendor_details = document.get("vendor")
        vendor = vendor_details.get("name") if isinstance(vendor_details, dict) else None
        if result["invoice_id"] is None or not isinstance(vendor, str) or not vendor_key(vendor):
            result["reasons"] = [{"code": "ambiguous_or_missing_invoice_identity"}]
            return result
        try:
            vendor.encode("utf-8")
        except UnicodeError:
            result["reasons"] = [{"code": "invalid_invoice", "detail": "Invalid Unicode vendor name."}]
            return result
        content_hash = f"json:{raw_hash}"
        legacy_hash = None

        def load_json() -> dict:
            return parse_json_invoice(document, vendor)

        load_invoice = load_json
    else:
        text = "\n".join(" ".join(line.split()) for line in text.splitlines() if line.strip())
        numbers = re.findall("^" + INVOICE_NUMBER + "$", text, re.MULTILINE)
        vendors = re.findall("^" + VENDOR + "$", text, re.MULTILINE)
        if len(numbers) == 1:
            result["invoice_id"] = invoice_key(f"INV-{numbers[0]}")
        if len(numbers) != 1 or len(vendors) != 1 or not vendor_key(vendors[0]):
            result["reasons"] = [{"code": "ambiguous_or_missing_invoice_identity"}]
            return result
        vendor = vendors[0]
        content_hash = "text:" + sha256(text.encode("utf-8")).hexdigest()
        legacy_hash = raw_hash

        def load_text() -> dict:
            return parse_invoice(text)

        load_invoice = load_text

    if not vendor_key(vendor) or (former_vendor is not None and not vendor_key(former_vendor)):
        result["reasons"] = [{"code": "ambiguous_or_missing_invoice_identity"}]
        return result
    try:
        return settle_invoice(
            db_path, result, vendor, former_vendor, content_hash, legacy_hash, model, load_invoice,
        )
    except sqlite3.Error as error:
        result["disposition"] = "error"
        result["reasons"] = [{"code": "database_error", "detail": str(error)}]
        result.pop("receipt", None)
        return result


def check_existing(
    db: sqlite3.Connection, result: dict, vendor: str, former_vendor: Optional[str],
    content_hash: str, legacy_hash: Optional[str],
) -> bool:
    """Resolve replay or changed content against current and former vendor names.

    The caller owns the transaction. The result receives a saved receipt or a
    review reason when an identity matches or may be linked by a vendor rename.
    The legacy hash preserves whitespace-tolerant replay for old text receipts.
    """
    names = (vendor_key(vendor), vendor_key(former_vendor or vendor))
    existing = db.execute(
        """SELECT id, vendor, amount_cents, content_sha256 FROM payments
           WHERE invoice_key(invoice_id) = ?
           AND (vendor_key(vendor) IN (?, ?) OR vendor_key(COALESCE(former_vendor, '')) IN (?, ?))
           ORDER BY (content_sha256 IN (?, ?)) DESC, id
           LIMIT 1""",
        (result["invoice_id"], *names, *names, content_hash, legacy_hash),
    ).fetchone()
    if existing is None:
        # An explicit rename and a reused invoice number warrant review when
        # the ledger cannot establish whether the vendor names are linked.
        possible_rename = db.execute(
            """SELECT 1 FROM payments WHERE invoice_key(invoice_id) = ?
               AND (? IS NOT NULL OR former_vendor IS NOT NULL) LIMIT 1""",
            (result["invoice_id"], former_vendor),
        ).fetchone()
        if possible_rename is not None:
            result["reasons"] = [{
                "code": "possible_vendor_rename_duplicate",
                "detail": "Invoice number already paid under a different vendor name. Verify vendor identity.",
            }]
            return True
        return False
    saved_receipt = receipt(existing["id"], existing["vendor"], existing["amount_cents"])
    if existing["content_sha256"] in (content_hash, legacy_hash):
        if existing["content_sha256"] == legacy_hash:
            # The original bytes verify an older payment before changing its fingerprint.
            db.execute(
                "UPDATE payments SET content_sha256 = ? WHERE id = ?", (content_hash, existing["id"])
            )
        result["disposition"] = "paid"
        result["reasons"] = [{"code": "existing_receipt"}]
        result["receipt"] = saved_receipt
    else:
        result["reasons"] = [{"code": "changed_paid_invoice"}]
        result["original_receipt"] = saved_receipt
    return True


def settle_invoice(
    db_path: Path, result: dict, vendor: str, former_vendor: Optional[str], content_hash: str,
    legacy_hash: Optional[str], model: Optional[Model], load_invoice: Optional[Callable[[], dict]],
) -> dict:
    """Resolve the identified invoice, then validate, approve and record any new receipt.

    Args:
        db_path: SQLite ledger.
        result: Disposition containing the source invoice ID and optional trace.
        vendor: Current vendor name from the source.
        former_vendor: Explicit former vendor name from the source, if present.
        content_hash: Format-specific fingerprint used for replay.
        legacy_hash: Prior text fingerprint, if applicable.
        model: Optional approval adapter.
        load_invoice: Parser or extractor for the unpaid invoice, if available.

    Returns the final disposition. SQLite errors propagate to the CLI boundary.
    """
    with closing(sqlite3.connect(db_path)) as db:
        db.row_factory = sqlite3.Row
        db.create_function("vendor_key", 1, vendor_key)
        db.create_function("invoice_key", 1, invoice_key)
        with db:
            db.execute("BEGIN IMMEDIATE")
            initialize_database(db)
            if check_existing(db, result, vendor, former_vendor, content_hash, legacy_hash):
                return result

        if load_invoice is None:
            result["reasons"] = [{
                "code": "model_required", "detail": "Supply --model with an Ollama tag or select --provider xai.",
            }]
            return result
        try:
            invoice = result["invoice"] = load_invoice()
        except ModelError as error:
            result["reasons"] = [{"code": "model_failure", "stage": "extraction", "detail": str(error)}]
            return result
        except ValueError as error:
            result["reasons"] = [{"code": "invalid_invoice", "detail": str(error)}]
            return result
        with db:
            db.execute("BEGIN")
            inventory = inventory_findings(db, invoice["items"])
        result["reasons"] = policy_issues(invoice, inventory)
        if model is not None:
            trace = result["trace"]["approval"] = {"inventory_findings": inventory}

            def lookup(skus: list[str]) -> dict:
                uri = db_path.resolve().as_uri() + "?mode=ro"
                with closing(sqlite3.connect(uri, uri=True)) as read_db, read_db:
                    read_db.row_factory = sqlite3.Row
                    read_db.execute("BEGIN")
                    return inventory_findings(read_db, {sku: invoice["items"][sku] for sku in skus})

            try:
                issue = approval(
                    model, result["invoice_id"], invoice, inventory, result["reasons"],
                    APPROVAL_LIMIT_CENTS, lookup, trace,
                )
            except ModelError as error:
                issue = {"code": "model_failure", "stage": "approval", "detail": str(error)}
            if issue:
                result["reasons"].append(issue)
        if result["reasons"]:
            return result

        # Model calls finish before the write lock. Recheck both mutable gates in
        # the transaction that creates the receipt.
        with db:
            db.execute("BEGIN IMMEDIATE")
            if check_existing(db, result, vendor, former_vendor, content_hash, legacy_hash):
                return result
            final_inventory = inventory_findings(db, invoice["items"])
            result["reasons"] = policy_issues(invoice, final_inventory)
            if model is not None and final_inventory != inventory:
                result["reasons"].append({"code": "inventory_changed_during_approval"})
            if result["reasons"]:
                return result
            amount_cents = invoice["amount_cents"]
            payment = db.execute(
                """INSERT INTO payments (vendor, former_vendor, invoice_id, content_sha256, amount_cents)
                   VALUES (?, ?, ?, ?, ?)""",
                (vendor, former_vendor, result["invoice_id"], content_hash, amount_cents),
            )
        result["disposition"] = "paid"
        result["reasons"] = [{"code": "approved_for_mock_payment"}]
        result["receipt"] = receipt(payment.lastrowid, vendor, amount_cents)
        return result


def main() -> int:
    """Print the CLI result and return a nonzero exit code for database errors."""
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--invoice_path", type=Path, required=True)
    parser.add_argument("--db_path", type=Path, default=Path("inventory.db"))
    parser.add_argument("--provider", choices=("ollama", "xai"), default="ollama",
                        help="Model provider (default: ollama)")
    parser.add_argument("--model", metavar="MODEL", help="Model name, e.g. qwen3:8b or grok-4.7")
    args = parser.parse_args()
    model: Optional[Model] = None
    if args.provider == "xai":
        model = GrokModel(args.model or "grok-4.7")
    elif args.model:
        model = OllamaModel(args.model)
    result = process_invoice(args.invoice_path, args.db_path, model)
    print(json.dumps(result))
    return int(result["disposition"] == "error")


if __name__ == "__main__":
    raise SystemExit(main())
