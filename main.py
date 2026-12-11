"""Deterministic invoice approval and mock payment for the two text layouts."""

import argparse
from collections import Counter
from contextlib import closing
from datetime import date
from hashlib import sha256
import json
from pathlib import Path
import re
import sqlite3
from unicodedata import category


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


def initialize_database(db):
    db.execute("CREATE TABLE IF NOT EXISTS inventory (item TEXT PRIMARY KEY, stock INTEGER)")
    db.executemany(
        "INSERT INTO inventory (item, stock) VALUES (?, ?) ON CONFLICT(item) DO NOTHING",
        INVENTORY,
    )
    db.execute("""
        CREATE TABLE IF NOT EXISTS payments (
            id INTEGER PRIMARY KEY,
            vendor TEXT NOT NULL,
            invoice_id TEXT NOT NULL,
            content_sha256 TEXT NOT NULL,
            amount_cents INTEGER NOT NULL CHECK (amount_cents > 0),
            UNIQUE (vendor, invoice_id)
        )
    """)


def stock_issues(db, items):
    issues = []
    for item, requested in items.items():
        row = db.execute("SELECT stock FROM inventory WHERE item = ?", (item,)).fetchone()
        if row is None:
            issues.append({"code": "unknown_item", "item": item, "requested": requested})
        elif not isinstance(row["stock"], int):
            issues.append({"code": "unknown_stock", "item": item, "requested": requested})
        elif requested > row["stock"]:
            issues.append({
                "code": "insufficient_stock",
                "item": item,
                "requested": requested,
                "available": row["stock"],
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


def process_invoice(invoice_path, db_path):
    result = {"invoice_id": None, "disposition": "review", "reasons": []}
    if invoice_path.suffix.lower() != ".txt":
        result["reasons"] = [{"code": "unsupported_format"}]
        return result
    try:
        contents = invoice_path.read_bytes()
        lines = contents.decode("utf-8-sig").splitlines()
    except (OSError, UnicodeError) as error:
        result["reasons"] = [{"code": "unreadable_invoice", "detail": str(error)}]
        return result

    text = "\n".join(" ".join(line.split()) for line in lines if line.strip())
    numbers = re.findall("^" + INVOICE_NUMBER + "$", text, re.MULTILINE)
    vendors = re.findall("^" + VENDOR + "$", text, re.MULTILINE)
    if len(numbers) == 1:
        result["invoice_id"] = invoice_key(f"INV-{numbers[0]}")
    if len(numbers) != 1 or len(vendors) != 1 or not vendor_key(vendors[0]):
        result["reasons"] = [{"code": "ambiguous_or_missing_invoice_identity"}]
        return result

    vendor = vendors[0]
    invoice_id = result["invoice_id"]
    try:
        return settle_invoice(db_path, result, text, contents, vendor)
    except sqlite3.Error as error:
        return {
            "invoice_id": invoice_id,
            "disposition": "error",
            "reasons": [{"code": "database_error", "detail": str(error)}],
        }


def settle_invoice(db_path, result, text, contents, vendor):
    invoice_id = result["invoice_id"]
    content_sha256 = "text:" + sha256(text.encode("utf-8")).hexdigest()
    legacy_sha256 = sha256(contents).hexdigest()
    with closing(sqlite3.connect(db_path)) as db, db:
        db.row_factory = sqlite3.Row
        db.create_function("vendor_key", 1, vendor_key)
        db.create_function("invoice_key", 1, invoice_key)
        # Serialize the receipt lookup and insert across concurrent invocations.
        db.execute("BEGIN IMMEDIATE")
        initialize_database(db)
        existing = db.execute(
            """SELECT id, vendor, amount_cents, content_sha256 FROM payments
               WHERE vendor_key(vendor) = ? AND invoice_key(invoice_id) = ?
               ORDER BY (content_sha256 IN (?, ?)) DESC, id
               LIMIT 1""",
            (vendor_key(vendor), invoice_id, content_sha256, legacy_sha256),
        ).fetchone()
        if existing is not None:
            saved_receipt = receipt(existing["id"], existing["vendor"], existing["amount_cents"])
            if existing["content_sha256"] in (content_sha256, legacy_sha256):
                if existing["content_sha256"] == legacy_sha256:
                    # The original bytes verify an older payment before changing its fingerprint.
                    db.execute(
                        "UPDATE payments SET content_sha256 = ? WHERE id = ?",
                        (content_sha256, existing["id"]),
                    )
                result["disposition"] = "paid"
                result["reasons"] = [{"code": "existing_receipt"}]
                result["receipt"] = saved_receipt
            else:
                result["reasons"] = [{"code": "changed_paid_invoice"}]
                result["original_receipt"] = saved_receipt
            return result

        try:
            invoice = parse_invoice(text)
        except ValueError as error:
            result["reasons"] = [{"code": "invalid_invoice", "detail": str(error)}]
            return result
        result["invoice"] = invoice

        result["reasons"] = stock_issues(db, invoice["items"])
        amount_cents = invoice["amount_cents"]
        if not 0 < amount_cents <= APPROVAL_LIMIT_CENTS:
            result["reasons"].append({
                "code": "amount_requires_review",
                "amount_cents": amount_cents,
                "approval_limit_cents": APPROVAL_LIMIT_CENTS,
            })
        if result["reasons"]:
            return result

        # Only an approved, stock-valid invoice with no prior payment reaches this insert.
        payment = db.execute(
            """INSERT INTO payments (vendor, invoice_id, content_sha256, amount_cents)
               VALUES (?, ?, ?, ?)""",
            (vendor, invoice_id, content_sha256, amount_cents),
        )
        result["disposition"] = "paid"
        result["reasons"] = [{"code": "approved_for_mock_payment"}]
        result["receipt"] = receipt(payment.lastrowid, vendor, amount_cents)
        return result


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--invoice_path", type=Path, required=True)
    parser.add_argument("--db_path", type=Path, default=Path("inventory.db"))
    args = parser.parse_args()
    result = process_invoice(args.invoice_path, args.db_path)
    print(json.dumps(result))
    return int(result["disposition"] == "error")


if __name__ == "__main__":
    raise SystemExit(main())
