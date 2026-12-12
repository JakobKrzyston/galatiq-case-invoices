# Acme invoice processing

Run a supplied invoice through intake, SQLite stock validation, approval, and
mock payment. The CLI prints a receipt or a review result that tells Accounts
Payable what to check. It supports the supplied TXT, CSV, JSON, and single-page
PDF layouts. The [project brief](docs/project-brief.md) defines the acceptance
checks and pilot decisions. The [original case](https://github.com/galatiq-ai/galatiq-case-invoices/tree/2f15015)
describes the assignment.

[Watch the 68-second captioned demo](https://github.com/user-attachments/assets/17dff593-e307-40ee-94b4-1ce978a3490f)
for a payment and replay, a stock exception, live PDF extraction and approval,
and a revised invoice shown alongside its original receipt.

## Quickstart

From the repository root, use Python 3.12 and a POSIX shell.

```bash
python3.12 -m venv .venv
source .venv/bin/activate
python --version
python -m unittest discover -s tests -v
```

The standard library is enough for these tests and the deterministic TXT,
CSV, and JSON demos. The tests use scripted model replies and mocked HTTP for
the model workflows. The [live demo](#live-local-model) uses the real PDF
reader and model.

## Reproduce the acceptance checks

### Clean payment, identical resend, and stock shortage

The CLI creates and seeds SQLite on first use. Keep the same database path
for the original and resend. In normal use, `--db_path` defaults to
`inventory.db` in the current directory.

```bash
demo_dir="$(mktemp -d)"
python main.py --invoice_path=data/invoices/invoice_1001.txt --db_path="$demo_dir/text.db" | python -m json.tool
python main.py --invoice_path=data/invoices/invoice_1001.txt --db_path="$demo_dir/text.db" | python -m json.tool
python main.py --invoice_path=data/invoices/invoice_1002.txt --db_path="$demo_dir/text.db" | python -m json.tool
```

INV-1001 produces `MOCK-000001` for $5,000. The resend returns that receipt
with `existing_receipt`. INV-1002 requests 20 GadgetX against 5 available and
totals $15,000, so it reports both `insufficient_stock` and
`amount_requires_review`. The ledger contains one payment.

### Changed invoice after payment

```bash
python main.py --invoice_path=data/invoices/invoice_1004.json --db_path="$demo_dir/revisions.db" | python -m json.tool
python main.py --invoice_path=data/invoices/invoice_1004_revised.json --db_path="$demo_dir/revisions.db" | python -m json.tool
```

The original pays $1,890. The revision returns `changed_paid_invoice`,
`invoice.amount_cents: 594000`, and `original_receipt.amount_cents: 189000`.
Use the same ledger to retain the original payment history.

### Approval boundary

```bash
cat > "$demo_dir/boundary.txt" <<'END_INVOICE'
INVOICE
Vendor: Widgets Inc.
Invoice Number: INV-2002
Date: 2026-01-15
Due Date: 2026-02-01
Items:
WidgetA qty: 1 unit price: $10,000.01
Total Amount: $10,000.01
Payment Terms: Net 15
END_INVOICE
python main.py --invoice_path="$demo_dir/boundary.txt" --db_path="$demo_dir/boundary.db" | python -m json.tool
```

`inventory["stock:WidgetA"]` shows `stock_verified` for one requested and 15
available. The only review reason is `amount_requires_review`. The test suite
also checks that exactly $10,000 is eligible and that a model proposal
cannot override the cap.

### Live local model

Install [Ollama](https://ollama.com/download) and make its CLI available on
your PATH. Start the loopback server with cloud features disabled. If a
server already owns the port, stop it or configure that instance for
local-only use.

```bash
OLLAMA_NO_CLOUD=1 OLLAMA_HOST=127.0.0.1:11434 ollama serve
```

In the terminal with the virtual environment active, install the reader and
pull the model once. After the downloads, the workflow runs offline. The
verified `qwen3:8b` model download was about 5.2 GB.

```bash
python -m pip install PyMuPDF==1.27.2.3
ollama pull qwen3:8b
model_dir="$(mktemp -d)"
python main.py --invoice_path=data/invoices/invoice_1012.pdf --db_path="$model_dir/inventory.db" --model=qwen3:8b > "$model_dir/trace.json"
python -m json.tool "$model_dir/trace.json"
```

In the verified run, the model cited line 13 for the line amount normalized from
`$3,500.O0` and line 18 for the $9,975 total. The approver called the
read-only inventory tool for all three SKUs, the critic accepted, and the
application issued a $9,975 receipt. Model uncertainty and failed source
checks route to review. Use a fresh ledger for each live extraction demo.
Once a matching receipt exists, a resend uses it without calling the model.

The [four-minute recording runbook](docs/recording-runbook.md) includes
commands to isolate the evidence, approval, critique, and receipt. It also
has a scripted correction fallback.

## How it works

1. **Intake.** `main.py` routes by file extension. TXT, CSV, and JSON layouts
   use deterministic parsers and reconcile line and invoice totals.
   `invoice_csv.py` translates both CSV layouts into the fields validated by
   `invoice_json.py`. Both supplied CSV layouts use USD amounts. For
   text-bearing PDFs and the scanned-style TXT, `invoice_pdf.py` checks the
   model's typed fields, every item row, and the source line references.
   One field can be corrected once.
2. **Validation and approval.** `main.py` seeds inventory with 15 WidgetA,
   10 WidgetB, 5 GadgetX, and 0 FakeItem. It aggregates quantities by SKU.
   With a model enabled, `invoice_model.py` runs a custom orchestration with
   an approver and a separate critic. The approver must request every SKU
   through a read-only SQLite connection and cite its findings. A supported
   objection permits one revision. Without a model flag, supported
   deterministic inputs use the application policy directly.
3. **Settlement.** `settle_invoice` in [main.py](main.py) rechecks identity,
   stock, and the positive USD total up to $10,000 under a SQLite write
   transaction before recording a mock receipt. Inference runs outside
   the write transaction. Inventory quantities remain available for
   subsequent checks because the prototype models verification and payment,
   rather than reserving units.
4. **Replays and review.** The ledger matches normalized vendor and invoice
   identities. PDF, scanned-style TXT, CSV, and JSON use file-byte hashes,
   while the other TXT layouts ignore whitespace differences. Changed
   content under a paid identity returns the saved receipt for reconciliation.
   The first successfully extracted submission also anchors the hash for an
   unpaid identity. A later valid revision is held as `changed_unpaid_invoice`.
   Earlier ledgers can match paid receipts immediately and start tracking
   unpaid submissions on the next valid extraction.

The CLI prints one JSON object per invocation. `source` identifies the file,
`invoice` contains the extracted fields, and `inventory` shows the findings
when stock is checked. Amounts use integer USD cents. `paid` and `review`
exit with status 0, while a database error exits with status 1. Use
`>> results.jsonl` to retain review decisions and evidence. SQLite stores
receipts and submission fingerprints. The CLI leaves review resolution
to staff.

| Review codes | What to check |
| --- | --- |
| `insufficient_stock`, `unknown_item`, `unknown_stock` | Match the SKU and quantity to the purchase order and receiving records. |
| `invalid_invoice`, `ambiguous_or_missing_invoice_identity` | Verify the original vendor, invoice number, due date, quantities, and totals. Request a corrected document if needed. |
| `amount_requires_review` | Check the amount and send an otherwise valid invoice over $10,000 to the designated approver. |
| `changed_paid_invoice`, `changed_unpaid_invoice`, `possible_vendor_rename_duplicate` | Verify vendor identity and compare the submitted document with the first submission and any prior receipt. |
| `model_failure`, `model_required`, `unresolved_critique` | Check the model trace and cited source. Retry a runtime failure with the same file or use manual review. |

## Verification and scope

The verification used Python 3.12.13, PyMuPDF 1.27.2.3, and Ollama
`qwen3:8b`. The supplied fixtures and the key policy cases were checked
through the CLI. Run the test suite for replay, concurrency, the approval
boundary, tool-call coverage, and supported and unsupported corrections.

| Input | Verified result |
| --- | --- |
| INV-1001 TXT and identical resend | One $5,000 receipt. The resend returned it. |
| INV-1002 TXT | 20 GadgetX requested, 5 available. The shortage and $15,000 total each blocked payment. |
| INV-1004 JSON and its revision | One $1,890 receipt. The $5,940 revision went to review alongside that receipt. |
| INV-1011 and INV-1012 PDFs | Local model runs paid $3,000 and $9,975 on separate fresh ledgers. |
| Stock-valid $10,000.01 invoice | Stock verified. Amount held. Zero payments. |
| INV-1006 and INV-1015 CSV | Paid $2,750 and $6,500. |
| INV-1007 CSV, INV-1013 JSON and PDF | Held before stock validation because the amounts did not reconcile. |
| INV-1008 TXT and INV-1016 JSON | Held for unknown SKUs. |
| INV-1010 and INV-1011 TXT | Paid $7,185 and $3,000. INV-1010 aggregates 12 WidgetA across two rows. |
| INV-1003 TXT and INV-1009 JSON | Held for invalid invoice fields and missing vendor identity, respectively. |
| INV-1005 JSON | Held for stock and amount. |
| INV-1012 TXT and PDF without a model on a fresh ledger | Both reported `model_required`. |
| INV-1014 XML | Reported `unsupported_format`. XML and image-only OCR are outside the supported layouts. |

Fixture checks use fresh ledgers except where the scenario needs history.
The TXT and PDF representations of the same invoice share a vendor and
invoice identity. Submitting a different representation after payment
routes to review with the existing receipt.

The case allows a local model for offline operation. The optional Grok
adapter uses `--provider xai` and `XAI_API_KEY` and sends invoice data to
xAI. Automated tests mock that route. Live verification used Ollama.

## Build history

The first delivery proved the deterministic payment path with one clean
invoice and one stock exception, then hardened receipt reuse and concurrent
settlement. The model integration added sourced messy-document extraction,
a stock lookup tool, an approver and critic, and bounded correction. The
submission pass added INV-1004 JSON replay and revision handling. The
verification pass closed CSV and other supplied text-bearing layout gaps,
exposed stock and revised amounts in CLI results, and added the hold for
changes to a validated but unpaid submission.
