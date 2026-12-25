from collections import Counter, defaultdict
from math import isclose
from time import perf_counter
import unicodedata

from odoo import Command
from odoo.exceptions import UserError

MESSAGES = {
    "invalid_sku": "Supply a text SKU of 1–255 characters without control characters.",
    "invalid_serial": "Supply a text serial of 1–255 characters without control characters.",
    "unknown_sku": "Check the internal reference.",
    "ambiguous_sku": "Multiple products share this reference.",
    "unexpected_product": "Product is absent from the purchase receipt.",
    "non_serial_product": "Product is not serial tracked.",
    "duplicate": "Repeated serial for this product or SKU.",
    "stock": "Serial already in internal or transit stock.",
    "open_receipt": "Serial assigned to another open supplier receipt.",
    "ambiguous_lot": "Several applicable lot masters. Review inventory.",
}
FLAGS = ("unknown_sku", "ambiguous_sku", "unexpected_product", "non_serial_product", "duplicate")


def normalize(value, numeric):
    text = value.strip()
    if (numeric or not text or len(text) > 255
            or any(unicodedata.category(c) == "Cc" for c in value)):
        return ""
    return text


def inventory(picking, pairs):
    env = picking.env
    scope = [False, picking.company_id.id]
    products = list({p for p, _ in pairs})
    names = list({s for _, s in pairs})
    lots = env["stock.lot"].with_context(skip_preprocess_gs1=True).search([
        ("company_id", "in", scope), ("product_id", "in", products), ("name", "in", names)])
    masters = defaultdict(list)
    for lot in lots:
        masters[lot.product_id.id, lot.name].append(lot.id)
    occupied = set(env["stock.quant"].search([
        ("company_id", "in", scope), ("location_id.usage", "in", ["internal", "transit"]),
        ("quantity", ">", 0), ("lot_id", "in", lots.ids)]).lot_id.ids)
    pending = env["stock.move.line"].search([
        ("company_id", "=", picking.company_id.id), ("picking_id", "!=", picking.id),
        ("picking_id", "!=", False), ("state", "not in", ["done", "cancel"]),
        ("location_id.usage", "=", "supplier"), ("picking_type_id.code", "=", "incoming"),
        ("product_id", "in", products), "|", ("lot_name", "in", names), ("lot_id", "in", lots.ids)])
    other = {(line.product_id.id, line.lot_id.name or line.lot_name) for line in pending}
    return masters, occupied, other


def evaluate(picking, moves, rows, timings):
    start = perf_counter()
    env = picking.env
    matched = defaultdict(list)
    for move in moves:
        matched[move.product_id.id].append(move.id)
    present = set(picking.move_ids.filtered(
        lambda m: m.purchase_line_id and m.state not in ("cancel", "done")).product_id.ids)
    identifiers = [(normalize(a, flags[0]), normalize(b, flags[1])) for _, a, b, flags in rows]
    products = defaultdict(list)
    for product in env["product.product"].search([
            ("default_code", "in", list({a for a, _ in identifiers if a})),
            ("company_id", "in", [False, picking.company_id.id])]):
        products[product.default_code].append(product)
    lines, issues, keys = [], [], []
    for (number, a, b, _), (sku, serial) in zip(rows, identifiers):
        errors = []
        candidates = products[sku]
        product = candidates[0] if len(candidates) == 1 else None
        pid = product.id if product else False
        if not sku:
            errors.append("invalid_sku")
        elif not candidates:
            errors.append("unknown_sku")
        elif not product:
            errors.append("ambiguous_sku")
        else:
            if pid not in present or (product.tracking == "serial" and pid not in matched):
                errors.append("unexpected_product")
            if product.tracking != "serial":
                errors.append("non_serial_product")
        if not serial:
            errors.append("invalid_serial")
        keys.append((pid or sku, serial) if sku and serial else None)
        issues.append(errors)
        lines.append(dict(source_row_number=number, raw_sku=a.replace("\0", r"\x00"),
                          raw_serial_number=b.replace("\0", r"\x00"), normalized_sku=sku,
                          serial_number=serial, product_id=pid,
                          matched_move_ids=[Command.set(matched.get(pid, []))]))
    counts = Counter(k for k in keys if k)
    timings["sku"] = perf_counter() - start
    start = perf_counter()
    masters, occupied, pending = inventory(picking, [k for k in counts if isinstance(k[0], int)])
    timings["inventory"] = perf_counter() - start
    declared, valid = defaultdict(set), defaultdict(set)
    affected, supplied, totals = Counter(), Counter(), Counter()
    for line, errors, key in zip(lines, issues, keys):
        pid = line["product_id"]
        if counts[key] > 1:
            errors.append("duplicate")
        lots = masters.get(key, [])
        if len(lots) > 1:
            errors.append("ambiguous_lot")
        if occupied.intersection(lots):
            errors.append("stock")
        if key in pending:
            errors.append("open_receipt")
        if pid in matched:
            supplied[pid] += 1
            affected[pid] += bool(errors)
            if key:
                declared[pid].add(key[1])
                if not errors:
                    valid[pid].add(key[1])
        conflict = bool({"stock", "ambiguous_lot", "open_receipt"}.intersection(errors))
        totals.update(errors)
        totals["conflict"] += conflict
        totals["invalid"] += bool(errors)
        line.update(existing_lot_id=lots[0] if len(lots) == 1 else False,
                    validation_status="invalid" if errors else "valid",
                    issue_codes=",".join(errors), error_message=" ".join(MESSAGES[e] for e in errors),
                    has_existing_stock_conflict=conflict,
                    **{"is_" + f: f in errors for f in FLAGS})
    expected = Counter()
    for move in moves:
        product = move.product_id
        qty = move.uom_id._compute_quantity(move.product_uom_qty, product.uom_id, round=False)
        if qty < 0 or not isclose(qty, round(qty), abs_tol=1e-8, rel_tol=0):
            raise UserError(f"Correct demand for {product.display_name}. Expected whole serial units.")
        expected[product.id] += round(qty)
    details = []
    for pid, qty in expected.items():
        unique = len(declared[pid])
        details.append(dict(product_id=pid, expected=qty, supplied=supplied[pid], unique_qty=unique,
                            eligible=len(valid[pid]), invalid=affected[pid],
                            shortage=max(qty - unique, 0), excess=max(unique - qty, 0)))
    shortage = sum(d["shortage"] for d in details)
    excess = sum(d["excess"] for d in details)
    invalid = totals["invalid"]
    summary = dict(
        state="preflight_exception" if invalid or shortage or excess else "preflight_ok",
        total_rows=len(rows), valid_rows=len(rows)-invalid, invalid_rows=invalid,
        duplicate_groups=sum(n > 1 for n in counts.values()),
        redundant_occurrences=sum(n-1 for n in counts.values()),
        existing_stock_conflict_rows=totals["conflict"], expected_serial_qty=sum(expected.values()),
        unique_supplier_serial_qty=sum(d["unique_qty"] for d in details),
        supplier_declared_shortage_qty=shortage, supplier_declared_excess_qty=excess,
        error_summary=f"{invalid} invalid rows. Supplier-declared shortage {shortage}, excess {excess}.",
        **{f + "_rows": totals[f] for f in FLAGS})
    return summary, lines, details
