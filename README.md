# Galatiq Case: Invoice Processing Automation

## Background

Acme Corp is a PE-backed manufacturing firm losing **$2M/year** on manual invoice processing. Invoices arrive via email as PDFs in messy formats with frequent errors. Staff manually extract data, validate against a legacy inventory database (inconsistent), obtain VP approval (via email chains), and process payment (via a banking API).

**Current pain points:**
- 30% error rate
- 5-day processing delays
- Frustrated stakeholders

## Objective

Build a **multi-agent system** that automates the end-to-end invoice processing workflow. The system must run as a working prototype — not just designs or slides.

## Workflow

The system should handle four stages:

1. **Ingestion** — Extract structured data from invoice documents (PDFs, text files). Fields include: Vendor, Amount, Items (with quantities), and Due Date. Expect unstructured text, typos, missing data, and potentially fraudulent entries.

2. **Validation** — Verify extracted data against a mock inventory database (SQLite). Flag mismatches such as quantity exceeding available stock or items not found in inventory.

3. **Approval** — Simulate VP-level review with rule-based decision-making (e.g., invoices over $10K require additional scrutiny). The agent should reason through approval/rejection with a reflection or critique loop.

4. **Payment** — If approved, call a mock payment function. If rejected, log the rejection with reasoning.

## Technical Requirements

- **LLM Integration**: Use xAI's Grok as the core reasoning engine (via the xAI API at https://grok.x.ai). Other models are acceptable if you don't have an API key.
- **Multi-Agent Orchestration**: Use a framework such as LangGraph, CrewAI, AutoGen, or a custom solution.
- **Agent Capabilities**: Function calling / tool use, structured outputs, and self-correction loops.
- **Runtime**: Assume no internet for external APIs — simulate everything locally.
- **Tech Stack**: Python (preferred), with libraries like `langchain`, `crewai`, `autogen`, `pdfplumber`, `PyMuPDF`, etc. Run locally — no cloud deployment.

## Provided Resources

### Mock Invoice Data

Sample invoices are provided in the `data/invoices/` directory in various formats (PDF, CSV, JSON, TXT). Use these as inputs for testing. The data intentionally includes a mix of clean entries and problematic ones — identifying and handling issues is part of the challenge.

### Mock Inventory Database (Required Setup)

Before running the system, you **must** create a local SQLite database that the validation agent will check invoices against. The sample invoices in `data/invoices/` reference specific items and quantities — your database needs to contain matching inventory records so the validation stage can flag mismatches, out-of-stock items, and unknown products.

Below is a starter schema and seed data that covers the core items referenced across the provided invoices:

```python
import sqlite3

conn = sqlite3.connect('inventory.db')  # Persist to file so all agents can access it
cursor = conn.cursor()

cursor.execute('CREATE TABLE IF NOT EXISTS inventory (item TEXT PRIMARY KEY, stock INTEGER)')
cursor.execute("""
    INSERT INTO inventory VALUES
    ('WidgetA', 15),
    ('WidgetB', 10),
    ('GadgetX', 5),
    ('FakeItem', 0)
""")
conn.commit()
```

**Why this matters:** The sample invoices are designed to test your validation logic against this database. For example:

| Scenario | Invoice | What should happen |
|---|---|---|
| Normal order within stock | INV-1001, INV-1004, INV-1006 | Items found, quantities valid — passes validation |
| Quantity exceeds stock | INV-1002 (requests 20× GadgetX, only 5 in stock) | Flagged as stock mismatch |
| Fraudulent / zero-stock item | INV-1003 (references FakeItem, 0 stock) | Flagged as out of stock or suspicious |
| Item not in database at all | INV-1008 (SuperGizmo, MegaSprocket), INV-1016 (WidgetC) | Flagged as unknown item |
| Invalid data | INV-1009 (negative quantity) | Flagged as data integrity issue |

You may extend the seed data with additional items or columns (e.g., unit price, category) to support richer validation — the above is the minimum needed to exercise the provided test invoices. If you want your system to also validate pricing or vendor information, consider adding tables for those as well.

### Mock Payment API

```python
def mock_payment(vendor, amount):
    print(f"Paid {amount} to {vendor}")
    return {"status": "success"}
```

### Grok API Setup

```python
from xai import Grok

client = Grok(api_key="your_key")
response = client.chat.completions.create(
    model="grok-3",
    messages=[{"role": "user", "content": "Reason about this..."}]
)
```

## Running the System

The default CLI uses Python's standard library and processes the INV-1001 and
INV-1002 text layouts with deterministic approval. It prints one JSON result per run.

```bash
python main.py --invoice_path=data/invoices/invoice_1001.txt --db_path=inventory.db
python main.py --invoice_path=data/invoices/invoice_1001.txt --db_path=inventory.db
python main.py --invoice_path=data/invoices/invoice_1002.txt --db_path=inventory.db
python -m unittest discover -s tests -v
```

The CLI seeds the SQLite database on first use. `--db_path` defaults to
`inventory.db`. Reuse the same file to replay an invoice and retrieve its
receipt. Inventory checks use the combined quantity per item without consuming
stock. A valid invoice with sufficient stock is eligible for mock payment when
its USD total is positive and at most $10,000. When both stock and amount fail
their checks, the result includes both reasons. Vendor names identify receipts
and due dates are checked for calendar validity.

- `paid` includes a `receipt`, with the amount in cents. Resends with only
  whitespace or line-ending differences return the same receipt.
- `review` includes reason codes. Receipt lookup ignores vendor case,
  punctuation, and repeated spaces, as well as leading zeros in the invoice
  number. A changed invoice under a paid identity includes `original_receipt`
  for reference.
- `error` includes a JSON reason for a SQLite failure and exits with status 1.

For databases created at the first checkpoint, replay the original file once
to enable whitespace-tolerant replay for its saved receipt.

### Local model demo

Install [Ollama](https://ollama.com/download) and the PDF text reader. Start
Ollama on its default loopback address with cloud features disabled. In a
separate shell, pull the model once before running offline.

```bash
python -m pip install PyMuPDF
OLLAMA_NO_CLOUD=1 ollama serve
```

```bash
ollama pull qwen3:8b
demo_db="$(mktemp -d)/inventory.db"
python main.py --invoice_path=data/invoices/invoice_1012.pdf --db_path="$demo_db" --model=qwen3:8b | python -m json.tool
```

Use a fresh database to see approval run before payment. The demo supports the
single-page, text-bearing PDF layout used by INV-1012. The model extracts typed
values with numbered source lines. Code checks the corresponding snippets, all
item rows and the arithmetic. One identified field can be corrected once.
Ambiguity or a correction unsupported by the source routes to review.

The approver makes one read-only SQLite inventory call and cites the supplied
stock and amount findings. A separate critic can flag an unsupported claim or
missed finding once. A verified objection permits one revision, which code
checks against all findings and policy. The JSON trace records those steps and
any correction. Validation failures, insufficient stock, totals above $10,000,
model failures and unresolved disagreements route to review. The payment
transaction rechecks inventory and prior receipts.

An identical PDF resend returns the saved receipt even without the model flag.
Duplicate detection includes an explicit former vendor name on the PDF.
A changed invoice matching a paid identity goes to review with the original
receipt. If a rename is present and a different vendor has already been paid
under the same invoice number, the workflow asks AP to verify vendor identity.

Run the deterministic model tests to exercise both retry limits without Ollama.

```bash
python -m unittest discover -s tests -p test_model_workflow.py -v
```

### Grok cloud demo

Ollama remains the default provider when you supply a model. To opt in to Grok,
export `XAI_API_KEY` in your shell and select `--provider xai`. The default xAI
model is `grok-4.7`.

Run from the repository root in the shell where you exported the key. PyMuPDF
is required to read the PDF. The fresh database exercises approval before
payment, and `tee` saves the full JSON trace.

```bash
run_dir="$(mktemp -d)"
python3 main.py --invoice_path=data/invoices/invoice_1012.pdf \
  --db_path="$run_dir/inventory.db" --provider xai --model grok-4.7 \
  | tee "$run_dir/trace.json"
```

The verified live run for INV-1012 extracted the $9,975.00 total from PDF
line 18 on the first pass. It read the line 13 value `$3,500.O0` as
`$3,500.00` and needed no correction. Grok requested one read-only
`inventory_lookup` covering all three SKUs. SQLite returned requested versus
available quantities of 12/15 for WidgetA, 7/10 for WidgetB, and 4/5 for
GadgetX. The critic returned `accept` on the first pass, and the workflow
issued mock receipt `MOCK-000001` for $9,975.00.

This sends invoice text and relevant inventory findings to xAI and incurs API
usage charges. The Responses API requests set `store: false`. Inventory lookup,
policy checks and mock payment still execute in local code.

## Evaluation Criteria

- **Functionality** — Does the system work end-to-end?
- **Code Quality** — Clean, testable, well-structured code with error handling and observability
- **Agentic Sophistication** — LLM integration, multi-agent flow, tool use, self-correction loops
- **Shipping Mindset** — Valuable MVP delivered under ambiguity; scope ruthlessly cut where needed
- **Presentation** — Clear translation of technical decisions to business impact
- **Above/Beyond** - Have you made it your own? Implemented additional features that make the solution feel great? Expanded assumptions? Added to test cases?
- **UI/UX** - Users will understand and enjoy using this system.

## Submission

Submit your solution as a link to a public GitHub repository — GitHub only (github.com).
