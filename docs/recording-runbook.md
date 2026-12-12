# Four-minute recording runbook

## Before recording

Use the repo root, activate the README's Python 3.12 environment, and install
the PDF dependency. Have `jq` and `sqlite3` on PATH. Start Ollama and pull
`qwen3:8b` as shown in the [README](../README.md#live-local-model).
In the shell you will record, capture a genuine local trace first. Keep this
shell open so the recording commands can use the saved path.

```bash
record_dir="$(mktemp -d)"
python main.py --invoice_path=data/invoices/invoice_1012.pdf --db_path="$record_dir/preflight.db" --model=qwen3:8b > "$record_dir/preflight.json"
jq -e '.disposition == "paid" and .receipt.amount_cents == 997500 and .trace.approval.critique.verdict == "accept"' "$record_dir/preflight.json"
```

Expect `true`. Start the recording with `text.db`, `pdf.db`, and `json.db`
absent from `record_dir`. The clean and shortage scenes share `text.db`.
The three INV-1004 calls share `json.db`. Fresh `pdf.db` lets the live PDF
execute extraction and approval. Repeat the preflight in a new temporary
directory before retakes.

## 0:00–0:45 · Clean payment and shortage

Say that routine invoices can go straight to a mock receipt and exceptions
give AP a reason to investigate.

```bash
python main.py --invoice_path=data/invoices/invoice_1001.txt --db_path="$record_dir/text.db" | python -m json.tool
python main.py --invoice_path=data/invoices/invoice_1002.txt --db_path="$record_dir/text.db" | python -m json.tool
```

Point to `approved_for_mock_payment`, `MOCK-000001`, and `500000` cents.
For INV-1002, point to `insufficient_stock`, `requested: 20`, `available: 5`,
and `amount_requires_review`. Both commands use deterministic application code.

## 0:45–2:05 · Live INV-1012 trace

```bash
python main.py --invoice_path=data/invoices/invoice_1012.pdf --db_path="$record_dir/pdf.db" --model=qwen3:8b > "$record_dir/live.json"
jq '{model: .trace.model, source_total: .trace.extraction.evidence.amount_cents, source_line_13: .trace.extraction.evidence.items[1], normalized_line_13: .trace.extraction.original.items[1].line_total_cents, lookup: .trace.approval.tool_result, proposal: .trace.approval.proposal, critic: .trace.approval.critique, receipt}' "$record_dir/live.json"
```

While the command runs, explain that this PDF has a text layer with scan-style
errors. Point to line 13's `$3,500.O0` and its normalized value `350000`,
then line 18's `$9,975.00`. Call out GadgetX in the lookup, 4 requested and
5 available. Show the proposal's finding IDs, critic `accept`, and the
receipt. The verified trace needed no revision.

If the live call takes too long or routes to review, use the preflight trace
and say when you captured it. The verified run took about 16 seconds on this
machine. If no saved live trace is available, use the scripted fallback and
say it tests successful and unsuccessful corrections with fixture text and
scripted replies.

```bash
jq '{model: .trace.model, source_total: .trace.extraction.evidence.amount_cents, source_line_13: .trace.extraction.evidence.items[1], normalized_line_13: .trace.extraction.original.items[1].line_total_cents, lookup: .trace.approval.tool_result, proposal: .trace.approval.proposal, critic: .trace.approval.critique, receipt}' "$record_dir/preflight.json"
```

```bash
python -m unittest discover -s tests -p test_model_workflow.py -k pdf_correction -v
```

## 2:05–3:05 · Replay and changed content

Use the supplied INV-1004 and its revision. The revision adds five GadgetX
and changes the total from $1,890 to $5,940. All three calls use the same
ledger and deterministic application code.

```bash
python main.py --invoice_path=data/invoices/invoice_1004.json --db_path="$record_dir/json.db" | python -m json.tool
python main.py --invoice_path=data/invoices/invoice_1004.json --db_path="$record_dir/json.db" | python -m json.tool
jq '{revision, subtotal, tax_amount, total}' data/invoices/invoice_1004_revised.json
python main.py --invoice_path=data/invoices/invoice_1004_revised.json --db_path="$record_dir/json.db" | python -m json.tool
sqlite3 "$record_dir/json.db" 'SELECT invoice_id, amount_cents FROM payments ORDER BY id'
```

Point to `189000` cents and `MOCK-000001` on the first run, then
`existing_receipt` with the same receipt on the resend. In the `jq` output,
point to R1's $5,940 total ($5,500 subtotal plus $440 in tax). In the next
output, point to `changed_paid_invoice` and `original_receipt` for $1,890.
The ledger query shows one line, `INV-1004|189000`.

Open the [R1 fixture](../data/invoices/invoice_1004_revised.json) and point to
the added GadgetX line and the note about a PO amendment. Explain what AP
would check before releasing any further payment.

1. Match the five additional GadgetX at $750 each to the approved PO
   amendment and confirm receiving recorded those five units.
2. Confirm with the vendor whether R1 replaces the original invoice or calls
   for a separate adjustment. Reconcile it against the original $1,890
   payment and check for any credits or adjustments already posted.
3. Verify the $4,050 difference ($3,750 for goods plus $300 in tax). Treat it
   as the amount to reconcile and keep the revision on hold until AP has
   verified the balance and obtained approval.

## 3:05–4:00 · Payment gate and scope

```bash
nl -ba main.py | sed -n '368,391p'
```

Point to [`settle_invoice` in main.py](../main.py#L368). After approval, line
374 acquires the SQLite write lock. Line 375 rechecks the identity and receipt,
lines 377–382 recheck stock and amount, and line 385 inserts the payment row.
The model calls finish before that lock is taken. This keeps the database
available during inference and catches a payment or stock change that happened
while the model was working. A regression test changes stock after the tool
call and confirms the ledger stays empty.

Close with the current scope. The supported layouts reach either a mock
receipt or an actionable review. Broader document intake and a persistent
review history remain open.
