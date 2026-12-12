# Acme invoice processing

A local Python CLI gives the team that processes invoices a mock payment
receipt or a review result with reason codes that tell the reviewer what to
check. SQLite holds stock and payment receipts. The offline
model demo extracts a messy PDF, checks inventory through a read-only tool, and
shows the approver and critic outputs in the same JSON result.

## Quickstart

From the root of a fresh checkout, use Python 3.12 and a POSIX shell.

```bash
python3.12 -m venv .venv
source .venv/bin/activate
python --version
python -m unittest discover -s tests -v
```

The TXT and JSON demos run on the Python standard library, as does the test
suite. Model-dependent tests use scripted responses or mocked HTTP. The PDF
workflow tests substitute fixture text for PDF reading.

## Demo

Pay INV-1001, resend it, then check the stock shortage in INV-1002. The CLI
creates and seeds a new SQLite database on first use. Reuse it for the replay.

```bash
demo_dir="$(mktemp -d)"
python main.py --invoice_path=data/invoices/invoice_1001.txt --db_path="$demo_dir/inventory.db" | python -m json.tool
python main.py --invoice_path=data/invoices/invoice_1001.txt --db_path="$demo_dir/inventory.db" | python -m json.tool
python main.py --invoice_path=data/invoices/invoice_1002.txt --db_path="$demo_dir/inventory.db" | python -m json.tool
```

Look for `MOCK-000001` for $5,000 on both INV-1001 runs. The replay shows
`existing_receipt`. INV-1002 requests 20 GadgetX against 5 available and also
exceeds the $10,000 limit. The ledger still has one payment.

### JSON replay and revision

Run the original INV-1004, resend it, then submit the $5,940 revision against
the same ledger.

```bash
json_dir="$(mktemp -d)"
python main.py --invoice_path=data/invoices/invoice_1004.json --db_path="$json_dir/inventory.db" | python -m json.tool
python main.py --invoice_path=data/invoices/invoice_1004.json --db_path="$json_dir/inventory.db" | python -m json.tool
python main.py --invoice_path=data/invoices/invoice_1004_revised.json --db_path="$json_dir/inventory.db" | python -m json.tool
```

The original pays $1,890 once, the identical resend returns that receipt, and
the revision returns `changed_paid_invoice` with the original receipt.

### Live local model

Install [Ollama](https://ollama.com/download) with its CLI on your PATH. In a
separate terminal, start the loopback server with cloud features disabled. If
Ollama already owns port 11434, configure that instance for local-only use.

```bash
OLLAMA_NO_CLOUD=1 OLLAMA_HOST=127.0.0.1:11434 ollama serve
```

From the repo root with the venv active, install the PDF reader and pull the
model once. After those downloads, the workflow runs offline. Use a fresh
database to see the model trace before a receipt exists.

```bash
python -m pip install PyMuPDF==1.27.2.3
ollama pull qwen3:8b
model_dir="$(mktemp -d)"
python main.py --invoice_path=data/invoices/invoice_1012.pdf --db_path="$model_dir/inventory.db" --model=qwen3:8b | tee "$model_dir/trace.json" | python -m json.tool
```

Look at `trace.extraction.evidence` for source lines 13 and 18, then
`trace.approval` for the tool result, proposal, and critic. The verified local
run paid $9,975 after the critic returned `accept`. See the
[four-minute recording runbook](docs/recording-runbook.md) for the replay and
revision commands and a saved-trace fallback.

## Workflow

The CLI parses the supported TXT and JSON layouts directly. For JSON it
reconciles USD line amounts, subtotal, tax and total before approval. An
identical JSON file replays by content hash. For the supported
single-page PDF with a text layer, the model returns typed invoice fields with
line references. Code checks the values, every item row, and the arithmetic
against the source. One flagged field can be corrected once. With a model
enabled, the approver requests one read-only SQLite lookup for every SKU and
proposes a disposition with finding IDs. A separate critic can flag an
unsupported claim or missed finding. A verified objection permits one
revision, which code checks against the complete set of findings. Model errors
and unresolved disagreements route to review.

Application code authorizes mock payment in [`settle_invoice`](main.py#L304).
It checks for an existing receipt and, under `BEGIN IMMEDIATE`, rechecks
identity, aggregated SKU quantities, and the positive USD total up to $10,000
before inserting a receipt. Stock checks leave inventory quantities intact.
The CLI emits a structured JSON disposition with reason codes. Review reasons
go to stdout and the ledger persists payments.

See the [project brief](docs/project-brief.md) for scope and assumptions and
the [original case](https://github.com/galatiq-ai/galatiq-case-invoices/tree/2f15015)
for the assignment.

## Fixture results

Python 3.12.13. **30 automated tests passed.** The CLI sweep
attempted all **19 supplied files** without a model, using fresh database
paths. Additional calls exercised the live model, replays, a changed TXT, and
a generated approval-boundary invoice. The expected column states the intended
case behavior or the expected result for the named check.

| Input or scenario | Expected outcome | Observed outcome | Model mode |
| --- | --- | --- | --- |
| INV-1001 TXT | Pay $5,000 | `paid` with one mock receipt and one payment row | None |
| INV-1001 identical resend | Reuse receipt | `existing_receipt` with the same receipt and one row | None |
| INV-1001 changed TXT ($5,010, same paid identity) | Hold and show the $5,000 receipt | `changed_paid_invoice` with `original_receipt` and one row | None |
| INV-1002 TXT | Hold for 20 GadgetX requested vs 5 on hand and a $15,000 total | `insufficient_stock` and `amount_requires_review`. Zero new payments in each run | None and live Ollama |
| INV-1004 JSON, identical resend, and $5,940 revision | Pay $1,890 once, reuse receipt on resend, hold the revision | `paid`, then `existing_receipt`, then `changed_paid_invoice` with the original $1,890 receipt. One payment row on the shared ledger | None |
| INV-1012 PDF, fresh database | Extract with evidence and pay $9,975 if verified | `paid`. Line 13 normalized `$3,500.O0` and line 18 supported the total. All three SKUs checked, critic accepted, no correction requested | Live Ollama |
| INV-1012 PDF, no model flag | Require model before first payment and reuse receipt after payment | `model_required` on a fresh database. `existing_receipt` with the same $9,975 receipt after payment | None |
| Generated INV-2002 TXT, $10,000.01 for one WidgetA | Pass stock and hold for amount | Zero payments. Deterministic CLI reported `amount_requires_review`. Live run also reported `unresolved_critique` after the critic challenged the valid `amount` citation | None and live Ollama |
| Scripted INV-1012 correction and approval boundary | Accept one source-supported correction. Block unsupported correction and proposed approval over the cap | The supported correction paid and the unsupported correction went to review. Stock-valid $10,000.01 went to review even when the double proposed approval | Scripted model, with fixture text substituted for PDF reading |
| INV-1003 TXT | Hold suspicious input and identify zero stock if reached | `invalid_invoice` before stock validation | None |
| INV-1008, 1010, 1011, 1012 TXT | Read identity and line items, then validate | 1008, 1010, 1012: `ambiguous_or_missing_invoice_identity`. 1011: `invalid_invoice`. All stopped before inventory, including the unknown SKUs in 1008 | None |
| INV-1011 and 1013 PDFs | Extract a clean PDF or hold for stock/amount and other issues | `invalid_invoice` at the PDF layout check, before any model call, even with the model flag | No model call |
| INV-1005, 1009, 1013, 1016 JSON | Hold for stock or amount, invalid fields, inconsistent amounts, or unknown SKU | 1005: `insufficient_stock` and `amount_requires_review`. 1009: `ambiguous_or_missing_invoice_identity` for the blank vendor. 1013: `invalid_invoice` for unreconciled amounts. 1016: `unknown_item` for WidgetC | None |
| CSV (1006, 1007, 1015) and XML (1014) | Read fields and validate against policy | `unsupported_format` for all four | None |

The parser covers the INV-1001 and INV-1002 text layouts, the supplied
structured USD JSON layout, and the text-bearing PDF layout used by INV-1012.
General OCR, broader PDF/TXT layouts, and CSV and XML intake remain open. An
unsupported nonzero tax line in the INV-1001 text layout can produce an
item-format error and routes to review. The optional Grok adapter requires
`--provider xai` and `XAI_API_KEY`. This verification used mocked xAI
responses and confirmed the missing-key error path. The live runs here used
Ollama. Selecting xAI requires network access and sends invoice data to xAI.

## Build sequence

| Stage | Delivered | Evidence used to move forward |
| --- | --- | --- |
| Deterministic CLI and payment | Parsed two TXT layouts, seeded inventory, and added a replay-safe SQLite mock payment ledger | INV-1001 paid and replayed, INV-1002 held. Claude's first review identified duplicate identity, database error, and missing policy reason issues. The hardened slice covered each with regression tests |
| Local model and critique | Added source-checked INV-1012 extraction, one inventory tool call, an independent critique, and a bounded revision. Grok was added as an opt-in provider | The live Ollama trace exercised extraction, tool use, approval, and payment. Scripted cases exercised corrections and objections. Claude's final local-model re-review confirmed the vendor rename and no-model PDF replay fixes |
| Verification and handoff | Added CI on the model integration PR, checked the merged code from a fresh checkout, then added JSON intake for the supplied revision scenario | PR CI passed. The fixture sweep and live trace established the demo scope. The JSON follow-up passed 30 tests and verified the payment, replay, and revision on one ledger |

The brief planned PDF, TXT, CSV, and JSON intake for the first delivery. The
implementation shipped the receipt and duplicate-payment safeguards first, then
extended ingestion to one evidenced PDF layout. JSON support followed during
submission prep and made the supplied INV-1004 revision available for the demo.
