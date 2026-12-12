"""Read the supplied field/value and line-item CSV exports."""

import csv
from datetime import datetime
from decimal import Decimal
from io import StringIO
import re


FIELD_VALUE_HEADER = ["field", "value"]
ITEM_HEADER = ["Invoice Number", "Vendor", "Date", "Due Date", "Item", "Qty", "Unit Price", "Line Total"]
TOTAL_FIELDS = {"subtotal", "tax", "total"}


def read_csv(text: str) -> tuple[str, str, list[list[str]]]:
    """Read rows and identify the single invoice, before validating its amounts."""
    try:
        rows = list(csv.reader(StringIO(text, newline=""), strict=True))
    except csv.Error as error:
        raise ValueError(f"Invalid CSV: {error}.") from error
    if rows and rows[0] == FIELD_VALUE_HEADER:
        if any(len(row) != 2 for row in rows):
            raise ValueError("Expected two columns in each field/value CSV row.")
        numbers = [value for field, value in rows[1:] if field == "invoice_number"]
        vendors = [value for field, value in rows[1:] if field == "vendor"]
        if len(numbers) == len(vendors) == 1:
            return numbers[0], vendors[0], rows
    elif rows and rows[0] == ITEM_HEADER:
        if any(len(row) != len(ITEM_HEADER) for row in rows):
            raise ValueError("Expected eight columns in each line-item CSV row.")
        identities = {tuple(row[:4]) for row in rows[1:] if any(row[:6])}
        if len(identities) == 1:
            number, vendor, _, _ = identities.pop()
            return number, vendor, rows
    else:
        raise ValueError("Expected a field/value or line-item CSV header.")
    raise ValueError("Expected one consistent vendor, invoice number and invoice header.")


def _decimal(value: str) -> Decimal:
    if not re.fullmatch(r"[0-9]+(?:\.[0-9]{1,2})?", value):
        raise ValueError("Expected a nonnegative decimal amount with at most two decimal places.")
    return Decimal(value)


def _item(sku: str, quantity: str, price: str) -> dict:
    if not re.fullmatch(r"[0-9]+", quantity):
        raise ValueError("Expected an integer CSV quantity.")
    return {"item": sku, "quantity": int(quantity), "unit_price": _decimal(price)}


def csv_document(vendor: str, rows: list[list[str]]) -> dict:
    """Translate a CSV into the structured fields used for USD reconciliation."""
    items = []
    tax_rate = Decimal(0)
    if rows[0] == FIELD_VALUE_HEADER:
        fields = {}
        body = iter(rows[1:])
        for key, value in body:
            if key == "item":
                quantity, price = next(body, []), next(body, [])
                if not quantity or quantity[0] != "quantity" or not price or price[0] != "unit_price":
                    raise ValueError("Expected quantity and unit_price after each CSV item.")
                items.append(_item(value, quantity[1], price[1]))
            elif key in TOTAL_FIELDS | {"vendor", "invoice_number", "date", "due_date", "payment_terms"}:
                if key in fields:
                    raise ValueError(f"Repeated CSV field: {key}.")
                fields[key] = value
            else:
                raise ValueError(f"Unexpected CSV field: {key}.")
        due_date = fields.get("due_date", "")
        if _decimal(fields.get("tax", "")) != 0:
            raise ValueError("A nonzero tax amount requires an explicit tax rate.")
    else:
        fields = {}
        for row in rows[1:]:
            if any(row[:6]):
                if fields:
                    raise ValueError("CSV line items must precede the totals.")
                due_date = row[3]
                item = _item(*row[4:7])
                item["amount"] = _decimal(row[7])
                items.append(item)
            else:
                label = row[6]
                tax = re.fullmatch(r"Tax \(([0-9]{1,3})%\):", label)
                key = "tax" if tax else {"Subtotal:": "subtotal", "Total:": "total"}.get(label)
                if key is None or key in fields:
                    raise ValueError(f"Unexpected or repeated CSV total: {label}.")
                fields[key] = row[7]
                if tax:
                    tax_rate = Decimal(tax[1]) / 100
        if re.fullmatch(r"[0-9]{2}/[0-9]{2}/[0-9]{4}", due_date):
            due_date = datetime.strptime(due_date, "%m/%d/%Y").date().isoformat()
    if not TOTAL_FIELDS <= fields.keys():
        raise ValueError("CSV must specify subtotal, tax and total.")
    return {
        "vendor": {"name": vendor}, "currency": "USD", "due_date": due_date, "line_items": items,
        "subtotal": _decimal(fields["subtotal"]), "tax_amount": _decimal(fields["tax"]),
        "total": _decimal(fields["total"]), "tax_rate": tax_rate,
    }
