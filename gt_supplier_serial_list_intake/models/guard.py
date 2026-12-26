"""Coordinate receipt writers and let only stock.picking finish protected moves."""
from collections import Counter
from contextvars import ContextVar
from hashlib import sha256
from math import isclose

from odoo import api, fields, models
from odoo.exceptions import AccessError, UserError

from ..services.reconcile import physical

# Never take authorization from an RPC context. Only the native call stack can enter.
_finishing = ContextVar("gt_supplier_finishing", default=frozenset())
POLICY = "gt_require_supplier_serial_verification"


class SerialLock(models.Model):
    _name = "gt.supplier.serial.lock"
    _description = "Serial Transaction Coordination"
    _log_access = False
    _rec_name = "identity"

    identity = fields.Char(required=True)
    _unique_identity = models.Constraint("UNIQUE(identity)", "Duplicate serial lock.")


class OperationType(models.Model):
    _inherit = "stock.picking.type"

    gt_require_supplier_serial_verification = fields.Boolean(
        "Require Supplier Serial Verification", copy=False)

    def _gt_manager(self):
        if not self.env.user.has_group("stock.group_stock_manager"):
            raise AccessError("Only inventory managers may configure serial verification.")

    @api.constrains(POLICY, "code", "company_id")
    def _gt_validate_policy(self):
        for op in self.filtered(POLICY):
            if op.code != "incoming" or op.company_id not in self.env.companies:
                raise UserError("Choose an incoming operation type in an authorized company.")

    @api.model_create_multi
    def create(self, vals_list):
        if any(v.get(POLICY, self.env.context.get("default_" + POLICY)) for v in vals_list):
            self._gt_manager()
        return super().create(vals_list)

    def write(self, vals):
        if POLICY in vals:
            self._gt_manager()
        if {POLICY, "code", "create_backorder", "use_create_lots", "use_existing_lots"} & vals.keys():
            self.check_access("write")
            picks = self.env["stock.picking"].sudo().search([
                ("picking_type_id", "in", self.ids), ("state", "not in", ["cancel", "done"])])
            picks._gt_changed("Operation policy changed")
        return super().write(vals)


class ReceiptGuard(models.Model):
    _inherit = "stock.picking"

    gt_required = fields.Boolean("Serial verification required", readonly=True, copy=False)

    def _gt_candidates(self):
        return self.move_ids.filtered(lambda m: m.state not in ("cancel", "done")
                                      and m.purchase_line_id and m.product_id.tracking == "serial")

    def _gt_mark(self):
        for p in self:
            if not p.gt_required:
                super(ReceiptGuard, p.sudo()).write({"gt_required": True})

    def _gt_protected(self):
        self.ensure_one()
        p = self.sudo()
        return bool(p.gt_required or p.gt_batch_ids or (
            p.picking_type_id.gt_require_supplier_serial_verification
            and p.location_id.usage == "supplier" and p.location_dest_id.usage == "internal"
            and p._gt_candidates()))

    def _gt_serial_lock(self, pairs):
        # At REPEATABLE READ an advisory lock alone would still allow stale stock reads.
        # A concurrent insert/update forces the stale transaction to restart instead.
        keys = sorted({sha256(f"{pid}:{serial}".encode()).hexdigest() for pid, serial in pairs})
        if keys:
            self.env.cr.execute("""
                INSERT INTO gt_supplier_serial_lock (identity)
                SELECT unnest(%s::varchar[]) ORDER BY 1
                ON CONFLICT (identity) DO UPDATE SET identity=EXCLUDED.identity
            """, [keys])

    def _gt_changed(self, reason):
        for p in self.sudo().sorted("id"):
            if p.id in _finishing.get() or not (p.gt_required or p.picking_type_id.code == "incoming"):
                continue
            p._gt_lock()
            if p._gt_protected():
                p._gt_mark()
                p.gt_batch_ids._invalidate_review(reason)

    @api.model_create_multi
    def create(self, vals_list):
        if any("gt_required" in v for v in vals_list) or "default_gt_required" in self.env.context:
            raise AccessError("The receipt verification requirement is managed automatically.")
        return super().create(vals_list)

    def write(self, vals):
        if "gt_required" in vals:
            raise AccessError("The receipt verification requirement is managed automatically.")
        if {"partner_id", "company_id", "picking_type_id", "location_id", "location_dest_id", "state"} & vals.keys():
            self._gt_changed("Receipt scope changed")
            if vals.get("state") == "done":
                self._gt_reject_direct()
        return super().write(vals)

    def _gt_reject_direct(self):
        for p in self:
            if p.id not in _finishing.get() and p._gt_protected():
                raise UserError("Use the complete receipt workflow for protected serials.")

    def _gt_checks(self):
        reviews = {}
        for p in self.sorted("id"):
            if p.state != "done" and (p.gt_required or p.picking_type_id.code == "incoming"):
                p._gt_lock()
                if p._gt_protected():
                    reviews[p.id] = p._gt_verify()
        return reviews

    def button_validate(self):
        self._gt_checks()
        return super().button_validate()

    def _action_done(self):
        if not any(p.gt_required or p.picking_type_id.code == "incoming" for p in self):
            return super()._action_done()
        with self.env.cr.savepoint():
            reviews = self._gt_checks()
            before = {pid: self.browse(pid).backorder_ids for pid in reviews}
            token = _finishing.set(_finishing.get() | frozenset(reviews))
            try:
                result = super()._action_done()
                for pid, review in reviews.items():
                    p = self.browse(pid)
                    p._gt_complete(review, p.backorder_ids - before[pid])
            finally:
                _finishing.reset(token)
            return result

    def _gt_complete(self, review, backorders):
        moves = self.move_ids.filtered(lambda m: m.state == "done" and m.purchase_line_id
                                        and m.product_id.tracking == "serial")
        ops, counts, errors = physical(moves, completed=True)
        authorized = Counter((pid, s) for pid, s, status in review.evidence["results"] if status == "Matched")
        if self.state != "done" or errors or counts != authorized or not self.move_ids.filtered(
                lambda m: m.state == "done" and m.quantity > 0):
            raise UserError("Completed receipt differs from the confirmed operations. Stock changes rolled back.")
        remaining = Counter()
        for bo in backorders:
            pending = bo._gt_candidates()
            if pending:
                bo._gt_mark()
            for move in pending:
                product = move.product_id
                remaining[product.id] += move.uom_id._compute_quantity(
                    move.product_uom_qty, product.uom_id, round=False)
        expected = {} if self.env.context.get("cancel_backorder") else {
            v["product"]: v["shortage"] for v in review.evidence["products"]}
        if any(not isclose(remaining[pid], expected.get(pid, 0), abs_tol=1e-8, rel_tol=0)
               for pid in set(expected) | set(remaining)):
            raise UserError("Native backorder demand differs from the serial shortage. Check quantities by move.")
        outcome = "Backorder " + ", ".join(backorders.mapped("name")) if backorders else (
            "Remaining demand cancelled" if self.env.context.get("cancel_backorder") and review.shortage
            else "Received in full")
        review = review.sudo()
        review.write(dict(status="completed", completed_at=fields.Datetime.now(), completed_by_id=self.env.uid,
                          completion=dict(operations=ops, backorders=backorders.ids,
                                          remaining=dict(remaining)), outcome=outcome))
        review.batch_id.write(dict(state="completed", is_active_revision=False))
        review.batch_id._event("Receipt completed. " + outcome)


MOVE_FIELDS = {"picking_id", "product_id", "location_id", "location_dest_id", "company_id", "uom_id",
               "quantity", "picked", "state", "purchase_line_id", "product_uom_qty"}
LINE_FIELDS = {"picking_id", "move_id", "product_id", "location_id", "location_dest_id", "uom_id",
               "quantity", "picked", "lot_id", "lot_name", "owner_id", "company_id"}


class MoveGuard(models.Model):
    _inherit = "stock.move"

    @api.model_create_multi
    def create(self, vals_list):
        moves = super().create(vals_list)
        moves.picking_id._gt_changed("Move added")
        moves._gt_check_done_scope()
        return moves

    def _gt_check_done_scope(self):
        for move in self.filtered(lambda m: m.state == "done" and m.picking_id):
            p = move.picking_id
            if p.id in _finishing.get():
                continue
            p._gt_reject_direct()
            if (move.purchase_line_id and move.product_id.tracking == "serial"
                    and move.location_id.usage == "supplier" and move.location_dest_id.usage == "internal"
                    and p.picking_type_id.gt_require_supplier_serial_verification):
                raise UserError("Complete serial purchase moves through the receipt.")

    def write(self, vals):
        if MOVE_FIELDS.intersection(vals):
            picks = self.picking_id
            picks._gt_changed("Move changed")
            if vals.get("state") == "done" or {"picking_id", "purchase_line_id"} & vals.keys():
                picks._gt_reject_direct()
            if "picking_id" in vals:
                self.env["stock.picking"].browse(vals["picking_id"])._gt_changed("Move added")
        result = super().write(vals)
        if {"state", "picking_id", "purchase_line_id"} & vals.keys():
            self._gt_check_done_scope()
        return result

    def unlink(self):
        self.picking_id._gt_changed("Move removed")
        return super().unlink()

    def _action_done(self, cancel_backorder=False):
        self.picking_id._gt_reject_direct()
        return super()._action_done(cancel_backorder=cancel_backorder)


class LineGuard(models.Model):
    _inherit = "stock.move.line"

    def _gt_line_change(self):
        picks = self.picking_id | self.move_id.picking_id
        picks._gt_changed("Detailed operations changed")
        self.move_id._gt_check_done_scope()
        self._gt_coordinate()

    def _gt_coordinate(self):
        pairs = set()
        for line in self:
            if line.location_id.usage == "supplier" and line.product_id.tracking == "serial":
                serial = line.lot_id.name or line.lot_name
                if serial:
                    pairs.add((line.product_id.id, serial))
        self.env["stock.picking"]._gt_serial_lock(pairs)

    @api.model_create_multi
    def create(self, vals_list):
        lines = super().create(vals_list)
        lines._gt_line_change()
        return lines

    def write(self, vals):
        if LINE_FIELDS.intersection(vals):
            self._gt_line_change()
            if "move_id" in vals or "picking_id" in vals:
                (self.picking_id | self.move_id.picking_id)._gt_reject_direct()
        result = super().write(vals)
        if LINE_FIELDS.intersection(vals):
            self._gt_coordinate()
            if "move_id" in vals or "picking_id" in vals:
                self._gt_line_change()
        return result

    def unlink(self):
        self._gt_line_change()
        return super().unlink()

    def _action_done(self):
        (self.picking_id | self.move_id.picking_id)._gt_reject_direct()
        self._gt_coordinate()
        return super()._action_done()
