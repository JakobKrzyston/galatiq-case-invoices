"""Parse the supplied structured USD invoice layout."""

from collections import Counter
from datetime import date
from decimal import Decimal, DecimalException, ROUND_HALF_UP, localcontext
import json


def _unique_fields(pairs: list[tuple[str, object]]) -> dict:
    fields = {}
    for key, value in pairs:
        if key in fields:
            raise ValueError(f"Duplicate JSON field: {key}.")
        fields[key] = value
    return fields


def _reject_constant(value: str) -> None:
    raise ValueError(f"Invalid JSON number: {value}.")


def read_json(text: str) -> dict:
    """Load a JSON object with exact decimal numbers and unambiguous keys."""
    try:
        document = json.loads(
            text, parse_float=Decimal, parse_constant=_reject_constant,
            object_pairs_hook=_unique_fields,
        )
    except (DecimalException, RecursionError) as error:
        raise ValueError("Invalid JSON number or nesting.") from error
    if not isinstance(document, dict):
        raise ValueError("Expected a JSON invoice object.")
    return document


def _money_cents(value: object, field: str) -> int:
    if type(value) not in (int, Decimal) or value < 0:
        raise ValueError(f"{field} must be a nonnegative USD number.")
    try:
        amount = Decimal(value).quantize(Decimal("0.01"))
    except DecimalException as error:
        raise ValueError(f"{field} exceeds supported USD precision.") from error
    if amount != value:
        raise ValueError(f"{field} must be an exact number of cents.")
    return int(amount.scaleb(2))


def parse_json_invoice(document: dict, vendor: str) -> dict:
    """Validate USD amounts and line items before applying stock and approval policy."""
    if document.get("currency") != "USD":
        raise ValueError("Expected USD currency.")
    due_date = document.get("due_date")
    if not isinstance(due_date, str) or date.fromisoformat(due_date).isoformat() != due_date:
        raise ValueError("Expected a due date in YYYY-MM-DD format.")

    rows = document.get("line_items")
    if not isinstance(rows, list) or not rows:
        raise ValueError("Expected at least one JSON line item.")
    quantities = Counter()
    line_total = 0
    for row in rows:
        if not isinstance(row, dict):
            raise ValueError("Expected a JSON object for each line item.")
        sku, quantity = row.get("item"), row.get("quantity")
        if not isinstance(sku, str) or not sku.strip() or type(quantity) is not int or quantity <= 0:
            raise ValueError("Every line item must have a SKU and a positive integer quantity.")
        sku.encode("utf-8")
        row_total = quantity * _money_cents(row.get("unit_price"), "Unit price")
        if "amount" in row and _money_cents(row["amount"], "Line amount") != row_total:
            raise ValueError("Line amount does not match quantity times unit price.")
        line_total += row_total
        quantities[sku] += quantity

    subtotal = _money_cents(document.get("subtotal"), "Subtotal")
    tax = _money_cents(document.get("tax_amount"), "Tax amount")
    total = _money_cents(document.get("total"), "Total")
    rate = document.get("tax_rate")
    if type(rate) not in (int, Decimal) or not 0 <= rate <= 1:
        raise ValueError("Tax rate must be a decimal fraction between 0 and 1.")
    rate = Decimal(rate)
    with localcontext() as context:
        context.prec = len(rate.as_tuple().digits) + len(str(subtotal))
        expected_tax = (subtotal * rate).to_integral_value(rounding=ROUND_HALF_UP)
    if subtotal != line_total or tax != expected_tax or total != subtotal + tax:
        raise ValueError("Line amounts, subtotal, tax and total do not reconcile.")
    return {"vendor": vendor, "due_date": due_date, "amount_cents": total, "items": dict(quantities)}
