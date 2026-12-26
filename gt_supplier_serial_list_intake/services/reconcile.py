"""Prepare the evidence without writing stock or intake records."""
from collections import Counter, defaultdict
from hashlib import sha256
import json
from math import isclose
from time import perf_counter

from odoo.exceptions import UserError

from .files import parse
from .preflight import evaluate, inventory


def physical(moves, completed=False):
    operations, errors = [], defaultdict(set)
    seen = Counter()
    lines = moves.move_line_ids
    lines.fetch(["move_id", "product_id", "lot_id", "lot_name", "uom_id", "quantity",
                 "quantity_product_uom", "picked", "location_id", "location_dest_id",
                 "owner_id", "picking_id"])
    lines.lot_id.fetch(["name", "company_id", "product_id"])
    for line in lines.sorted("id"):
        move, product, lot = line.move_id, line.product_id, line.lot_id
        serial = lot.name if lot else line.lot_name
        qty = line.uom_id._compute_quantity(line.quantity, product.uom_id, round=False)
        operations.append([line.id, move.id, product.id, line.uom_id.id, line.quantity, qty,
                           line.picked, lot.id, serial, line.lot_name, line.location_id.id,
                           line.location_dest_id.id, line.owner_id.id, line.picking_id.id])
        key = (product.id, serial or "")
        if (product != move.product_id or line.picking_id != move.picking_id
                or line.location_id.usage != "supplier" or line.location_dest_id.usage != "internal"):
            errors[key].add("invalid_operation")
        if not completed and (not line.picked or not line.quantity):
            continue
        if not serial or not serial.strip():
            errors[key].add("physical_serial_missing")
        if (not isclose(qty, 1, abs_tol=1e-8, rel_tol=0) or line.quantity_product_uom != 1
                or not line.picked or not move.picked):
            errors[key].add("invalid_serial_quantity")
        if (completed and not lot) or (lot and (
                lot.product_id != product or (lot.company_id and lot.company_id != move.company_id)
                or (line.lot_name and line.lot_name != serial))):
            errors[key].add("invalid_product_lot")
        if serial:
            seen[key] += 1
            if seen[key] > 1:
                errors[key].add("physical_duplicate")
    return operations, seen, errors


def prepare(pick, batch, moves, timings):
    t = perf_counter()
    attachment = batch.source_attachment_id
    data = attachment.raw.content if attachment and attachment.raw else b""
    if (batch.partner_id != pick.partner_id or attachment.res_model != batch._name
            or attachment.res_id != batch.id or sha256(data).hexdigest() != batch.source_file_hash):
        raise UserError("Supplier or original file changed. Replace the declaration.")
    rows, digest = parse(batch.original_filename, data)
    if digest != batch.canonical_content_hash:
        raise UserError("Supplier file integrity check failed.")
    _, lines, details = evaluate(pick, moves, rows, timings)
    declared, actual = defaultdict(set), defaultdict(set)
    problems = defaultdict(set)
    masters = []
    expected = {d["product_id"]: d["expected"] for d in details}
    for line in lines:
        pid, serial = line["product_id"], line["serial_number"]
        if pid in expected and serial:
            declared[pid].add(serial)
        if line["issue_codes"]:
            problems[pid, serial].update(line["issue_codes"].split(","))
        if line["existing_lot_id"]:
            masters.append([pid, serial, line["existing_lot_id"]])
    timings["supplier_ex_inventory"] = perf_counter() - t - timings["inventory"]
    t = perf_counter()
    ops, counts, errors = physical(moves)
    timings["physical"] = perf_counter() - t
    t = perf_counter()
    extra = [k for k in counts if k[1] not in declared[k[0]]]
    if extra:
        lots, occupied, pending = inventory(pick, extra)
        for key in extra:
            if occupied.intersection(lots[key]) or key in pending or len(lots[key]) > 1:
                errors[key].add("existing_stock_conflict")
    timings["inventory"] += perf_counter() - t
    t = perf_counter()
    for key, codes in errors.items():
        problems[key].update(codes)
    for pid, serial in counts:
        if serial not in declared[pid]:
            problems[pid, serial].add("unexpected_physical_serial")
        if not errors.get((pid, serial), set()) - {"physical_duplicate"}:
            actual[pid].add(serial)
    products, summary, results = [], Counter(), []
    for pid, qty in sorted(expected.items()):
        d, a = declared[pid], actual[pid]
        values = dict(expected=qty, declared=len(d), physical=len(a), matched=len(a & d),
                      missing=len(d - a), unexpected=len(a - d), shortage=max(qty-len(a), 0),
                      excess=max(len(a)-qty, 0), declared_shortage=max(qty-len(d), 0),
                      declared_excess=max(len(d)-qty, 0))
        if values["excess"]:
            problems[pid, ""].add("physical_excess")
        if values["declared_excess"]:
            problems[pid, ""].add("declared_excess")
        products.append(dict(values, product=pid))
        summary.update(values)
        for serial in sorted(a | d):
            results.append([pid, serial, "Matched" if serial in a and serial in d else
                            "Missing" if serial in d else "Unexpected"])
    summary["duplicates"] = sum(n-1 for n in counts.values())
    issues = [[p, s, sorted(v)] for (p, s), v in sorted(problems.items())]
    if not any(m.picked and m.quantity > 0 for m in pick.move_ids if m.state not in ("cancel", "done")):
        problems[False, ""].add("no_picked_quantity")
        issues.append([False, "", ["no_picked_quantity"]])
    status = "exception" if issues else "approval" if summary["shortage"] else "verified"
    timings["matching"] = perf_counter() - t
    t = perf_counter()
    policy = pick.picking_type_id
    evidence = dict(receipt=pick.id, company=pick.company_id.id, supplier=pick.partner_id.id,
                    revision=batch.revision_number, batch=batch.id, digest=digest,
                    policy=[policy.id, policy.gt_require_supplier_serial_verification,
                            policy.create_backorder, policy.use_create_lots, policy.use_existing_lots],
                    locations=[pick.location_id.id, pick.location_dest_id.id],
                    moves=[[m.id, m.product_id.id, m.purchase_line_id.id, m.product_uom_qty,
                            m.uom_id.id, m.product_id.uom_id.id, m.location_id.id,
                            m.location_dest_id.id, m.picked] for m in moves.sorted("id")],
                    lots=masters, operations=ops, products=products, results=results, issues=issues)
    fingerprint = sha256(json.dumps(evidence, sort_keys=True, separators=(",", ":")).encode()).hexdigest()
    timings["fingerprint"] = perf_counter() - t
    return dict(summary, fingerprint=fingerprint, evidence=evidence, status=status,
                blocking_count=sum(len(v) for v in problems.values()))
