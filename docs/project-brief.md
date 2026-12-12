# Acme Corp invoice processing · Project brief

## Objective

Help the team that processes invoices move routine invoices through faster and give reviewers a clear next action when an invoice needs attention. The first delivery will demonstrate the path from an invoice document to a mock payment or a documented exception for staff to investigate.

## First delivery

A local command-line prototype will accept the supplied PDF, text, CSV, and JSON invoices, extract vendor, invoice number, amount, line items and quantities, and due date, then check the invoice against seeded SQLite inventory. It will show the extracted values, relevant source evidence, and the reason for the final outcome. Email intake, live ERP and bank integrations, and a dedicated interface for invoice reviewers are outside this delivery.

The workflow will use a model for messy extraction and simulated VP review, a read-only inventory tool, and a bounded critique pass. It will run offline with a local model. Application code will enforce the validation, approval, and payment rules.

## Working policy

- **Routine invoices.** A valid USD invoice at or below $10,000 can proceed to mock payment after approval. Above $10,000, an otherwise valid invoice goes to additional review.
- **Exceptions.** Missing or ambiguous information, unknown items, and insufficient stock stop automatic payment. The result explains what the reviewer should check. Stock is evaluated on the total quantity per item across the invoice.
- **Resends and revisions.** An identical resend returns the existing receipt. Changed content under the same vendor and invoice number goes to review. If a mock payment already exists, show the original receipt alongside the changed invoice.

## Acceptance checks

| Scenario | Expected outcome |
|---|---|
| **INV-1001** · Clean invoice | One mock receipt for $5,000. Running it again returns the same receipt. |
| **INV-1002** · Stock shortage | Shows 20 GadgetX requested against 5 available. Routes to review with zero payments. |
| **INV-1012** · Messy PDF | Shows source evidence for normalized values. Unresolved payment-critical fields go to review. |
| **INV-1004 and its revision** · Changed total | After the $1,890 original is mock-paid, the $5,940 revision goes to review and displays the original receipt. |
| **Stock-valid invoice just over $10,000** · Approval boundary | Passes inventory validation and goes to review because of the amount. |

## Client decisions before a pilot

Ask the staff who process invoices and the receiving team which record settles an inventory discrepancy and who owns the exception through resolution. Confirm who can authorize high-value invoices and how staff handle revisions to paid invoices. Start with a batch staff have already processed, compare proposed outcomes with their decisions, and measure time to disposition and review volume. Investigate every invoice the prototype would have paid that staff would have held.
