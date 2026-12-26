# Supplier Serial List Intake

Odoo 20 Community · Golok Technology · OPL-1 · USD 49

Install openpyxl in the Odoo Python environment and install this extension from Apps with the Apps-only filter cleared. It uses stock and purchase_stock. Inventory users can open an eligible receipt and choose **Import Supplier List**. Use **Supplier Serial Intake** for history and **Review Rows** for filters. Managers can cancel an active intake while its receipt is eligible.

## Supplier file

Download the CSV or XLSX template from the wizard. Save CSV as UTF-8 (optional BOM) with comma or semicolon delimiters and consistent quoting and column counts. Use exactly one visible XLSX worksheet named **Supplier List**. Keep both identifier columns as text. Numeric or date cells produce row errors. No formulas, macros, external links, encrypted or legacy workbooks.

| Header | Also accepted |
| --- | --- |
| SKU | Internal Reference, Product Code |
| Serial Number | Serial, Serial No |

Header matching ignores case and outer whitespace. Use exactly one alias per column. Completely empty rows are ignored. Other columns do not contribute identifiers. Identifier comparison trims outer whitespace, preserves case, punctuation and leading zeroes, and rejects control characters. PostgreSQL cannot store NUL, so the raw display escapes it as `\x00`. The original bytes remain in the private attachment.

Maximum 5 MiB, 10,000 nonempty data rows, 255 characters per normalized identifier, 64 columns. CSV limit 50,000 physical lines. XLSX limit 20,000 worksheet rows, 128 archive entries, 24 MiB expanded XML, 350,000 XML elements and six million extracted identifier characters. Use the simple template without embedded objects.

## Interpretation

Only open incoming supplier-to-internal purchase moves for serial-tracked products count. Each move must convert to whole product units. The comparison uses current receipt demand, including partial demand, and counts distinct valid identifier pairs per eligible product. Duplicate groups contribute once. Inventory conflicts still contribute to declarations. Invalid rows, supplier-declared shortage or excess prevent Preflight OK. Positive internal or transit stock and serials on other open supplier move lines are checked within company visibility. A lot master alone is harmless.

**Preflight OK describes supplier paperwork only.** It provides no evidence of physical receipt, approval or right to validate. Import and reconciliation do not post stock or modify purchase quantities. The addon repeats the source, inventory and operation checks at approval and completion.

## Receiving

Inventory managers can enable **Require Supplier Serial Verification** for incoming operation types. The default is off. Importing a list also enrolls an eligible receipt. Cancellation of a file or disabling the policy does not release an enrolled receipt.

1. Enter the physically observed serials in standard **Detailed Operations**. Remove unreceived planned lines. In the Operations column selector enable **Picked** and check only received operations. A move-level check applies to its lines.
2. Choose **Reconcile Serials** to confirm the picked operations. Review product differences, blocking issues and the **Serial results** tab. Correct errors and reconcile again. The addon never fills a physical serial from the supplier file.
3. For a shortage with no blocking issue, an inventory manager opens the receipt and selects **Approve Shortage**. Enter the reason. A change to the scope requires fresh review and approval.
4. Validate normally and choose the appropriate native backorder option. The completed review records what Odoo received. A serialized purchase backorder needs its own supplier file and physical check. Use **Reconciliation History** for the original evidence.

After a concurrent edit, refresh the receipt and retry the action. If a product spans multiple purchase moves, distribute picked units within the demand on each move so native backorder demand matches the product shortage.

## Evidence and access

A changed declaration supersedes the prior revision. Reupload of equivalent ordered identifiers, including equivalent CSV and XLSX, rechecks the active original without replacing its file. Each changed result has an audit snapshot. Prior revisions remain accessible. On concurrent edits, refresh and retry. A failed import rolls back inside a savepoint.

Stock users have read-only evidence access constrained by company and receipt access. The import wizard is available to inventory users and the approval wizard to inventory managers. The private service checks receipt eligibility and group membership, derives the results under caller permissions, drops RPC defaults and elevates only for evidence persistence and linked attachment creation. Manager cancellation checks the same receipt and active state. A private event history records lifecycle changes without posting supplier files to chatter.

[Schedule Demo](mailto:patelyash.gokul@gmail.com?subject=Supplier%20Serial%20List%20Intake%20-%20Schedule%20Demo) · [Support](mailto:patelyash.gokul@gmail.com)
