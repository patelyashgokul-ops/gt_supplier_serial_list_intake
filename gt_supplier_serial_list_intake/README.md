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

**Preflight OK describes supplier paperwork only.** It provides no evidence of physical receipt, approval or right to validate. No inventory, accounting or purchase writes are performed. Recheck availability at physical completion in a later phase.

## Evidence and access

A changed declaration supersedes the prior revision. Reupload of equivalent ordered identifiers, including equivalent CSV and XLSX, rechecks the active original without replacing its file. Each changed result has an audit snapshot. Prior revisions remain accessible. On concurrent edits, refresh and retry. A failed import rolls back inside a savepoint.

Stock users have read-only evidence access constrained by company and receipt access. Only the transient wizard has CRUD permission. The private service checks receipt eligibility and group membership, derives the results under caller permissions, drops RPC defaults and elevates only for evidence persistence and linked attachment creation. Manager cancellation checks the same receipt and active state. A private event history records lifecycle changes without posting supplier files to chatter.

[Schedule Demo](mailto:patelyash.gokul@gmail.com?subject=Supplier%20Serial%20List%20Intake%20-%20Schedule%20Demo) · [Support](mailto:patelyash.gokul@gmail.com)
