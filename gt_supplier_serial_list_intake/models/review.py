import logging
from time import perf_counter

from odoo import api, fields, models
from odoo.exceptions import AccessError, UserError

from ..services.reconcile import prepare

_logger = logging.getLogger(__name__)
REVIEW = "gt.supplier.serial.reconciliation"
WIZARD = "gt.supplier.serial.shortage.approval.wizard"
STATES = [("exception", "Reconciliation exception"), ("approval", "Shortage approval required"),
          ("verified", "Verified"), ("approved", "Shortage approved"), ("completed", "Completed")]


class Reconciliation(models.Model):
    _name = REVIEW
    _inherit = "gt.supplier.serial.evidence"
    _description = "Serial Reconciliation"
    _order = "id desc"
    _rec_name = "batch_id"

    batch_id = fields.Many2one("gt.supplier.serial.batch", required=True, ondelete="restrict", check_company=True)
    fingerprint = fields.Char(required=True)
    evidence = fields.Json(required=True)
    status = fields.Selection(STATES + [("invalid", "Reconciliation required")], required=True)
    expected = fields.Integer()
    declared = fields.Integer()
    physical = fields.Integer()
    matched = fields.Integer()
    missing = fields.Integer()
    unexpected = fields.Integer()
    duplicates = fields.Integer()
    shortage = fields.Integer()
    excess = fields.Integer()
    declared_shortage = fields.Integer()
    declared_excess = fields.Integer()
    blocking_count = fields.Integer()
    approved_by_id = fields.Many2one("res.users", ondelete="restrict")
    approved_at = fields.Datetime()
    reason = fields.Text("Approval reason")
    approval_fingerprint = fields.Char()
    invalidated_at = fields.Datetime()
    invalidation = fields.Char()
    completed_at = fields.Datetime()
    completed_by_id = fields.Many2one("res.users", ondelete="restrict")
    completion = fields.Json()
    outcome = fields.Char()
    product_report = fields.Text(compute="_reports")
    serial_report = fields.Text(compute="_reports")
    discrepancies = fields.Text(compute="_reports")

    @api.depends("evidence")
    def _reports(self):
        for rec in self:
            data = rec.evidence
            names = {p.id: p.display_name for p in self.env["product.product"].browse(
                [v["product"] for v in data["products"]]).exists()}
            rec.product_report = "\n".join(
                names.get(v["product"], str(v["product"])) + " — " +
                ", ".join(f"{k.replace('_', ' ')} {n}" for k, n in v.items() if k != "product")
                for v in data["products"])
            rec.serial_report = "\n".join(
                f"{status} · {names.get(pid, pid)} · {serial}" for pid, serial, status in data["results"])
            rec.discrepancies = "\n".join(
                f"{names.get(pid, pid or 'Unknown SKU')} · {serial} · " +
                ", ".join({"stock": "Existing stock conflict", "open_receipt": "Other open receipt",
                           "duplicate": "Supplier duplicate"}.get(c, c.replace("_", " ").capitalize())
                          for c in codes) for pid, serial, codes in data["issues"])


class Batch(models.Model):
    _inherit = "gt.supplier.serial.batch"

    current_review_id = fields.Many2one(REVIEW, copy=False, check_company=True, ondelete="restrict")

    def _invalidate_review(self, reason):
        for batch in self.filtered("is_active_revision"):
            review = batch.current_review_id
            if review:
                review.write(dict(status="invalid", invalidated_at=fields.Datetime.now(), invalidation=reason))
                batch.write(dict(current_review_id=False, state="required"))
                batch._event(("Approval invalidated. " if review.approved_by_id else "Review invalidated. ") + reason)


class Receipt(models.Model):
    _inherit = "stock.picking"

    gt_reviews = fields.One2many(REVIEW, "picking_id", groups="stock.group_stock_user")
    gt_status = fields.Selection(STATES + [("required", "Reconciliation required")],
                                 compute="_gt_display", groups="stock.group_stock_user")
    gt_totals = fields.Char(compute="_gt_display", groups="stock.group_stock_user")

    @api.depends("gt_batch_ids.state", "gt_reviews.status", "gt_required", "gt_can_import",
                 "picking_type_id.gt_require_supplier_serial_verification")
    def _gt_display(self):
        for pick in self:
            review = pick.gt_reviews[:1]
            pick.gt_status = False
            pick.gt_totals = False
            if review and review.status != "invalid":
                pick.gt_status = review.status
                pick.gt_totals = " · ".join(f"{k.capitalize()} {review[k]}" for k in (
                    "expected", "declared", "physical", "matched", "missing", "unexpected",
                    "duplicates", "shortage", "excess"))
            elif pick.gt_can_import and (pick.gt_required or pick.gt_batch_ids or
                                         pick.picking_type_id.gt_require_supplier_serial_verification):
                pick.gt_status = "required"

    def _gt_current(self):
        self.ensure_one()
        self.check_access("write")
        self._gt_lock()
        moves = self._gt_authorize()
        batch = self.gt_batch_ids.filtered("is_active_revision")
        if not batch:
            raise UserError("Supplier serial verification is required. Import a supplier list first.")
        unrestricted = self.sudo()._gt_candidates()
        if (moves != self._gt_candidates() or set(moves.ids) != set(unrestricted.ids)
                or set(moves.move_line_ids.ids) != set(unrestricted.move_line_ids.ids)):
            raise UserError("Check purchase products, supplier, permissions and receipt locations.")
        batch.line_ids.fetch(["product_id", "serial_number"])
        self._gt_serial_lock((line.product_id.id, line.serial_number) for line in batch.line_ids
                             if line.product_id and line.serial_number)
        return batch, moves

    def _gt_clean(self):
        return self.with_context({}, allowed_company_ids=self.env.companies.ids)

    def action_gt_reconcile(self):
        start = perf_counter()
        queries = self.env.cr.sql_log_count
        self = self._gt_clean()
        batch, moves = self._gt_current()
        timings = {}
        values = prepare(self, batch, moves, timings)
        t = perf_counter()
        review = batch.current_review_id
        if not review or review.fingerprint != values["fingerprint"]:
            service = batch.sudo()
            service._invalidate_review("Replaced by new reconciliation")
            review = self.env[REVIEW].sudo().create(dict(
                values, batch_id=batch.id, company_id=self.company_id.id, picking_id=self.id))
            service.write(dict(state=review.status, current_review_id=review.id))
            service._event(dict(STATES)[review.status] + f" · {review.blocking_count} blocking issues")
        timings.update(snapshot=perf_counter()-t, overall=perf_counter()-start)
        _logger.info("Reconciliation expected=%d queries=%d seconds=%s", review.expected,
                     self.env.cr.sql_log_count - queries,
                     {k: round(v, 4) for k, v in timings.items()})
        return dict(type="ir.actions.act_window", res_model=REVIEW, view_mode="form",
                    res_id=review.id, name="Serial Verification")

    def action_gt_reviews(self):
        self.ensure_one()
        self.check_access("read")
        self.env[REVIEW].check_access("read")
        return dict(type="ir.actions.act_window", res_model=REVIEW, view_mode="list,form",
                    domain=[("picking_id", "=", self.id)], name="Reconciliation History")

    def action_gt_approve(self):
        if not self.env.user.has_group("stock.group_stock_manager"):
            raise AccessError("Inventory manager required.")
        self._gt_authorize()
        review = self.gt_batch_ids.filtered("is_active_revision").current_review_id
        if review.status != "approval":
            raise UserError("Reconcile a valid shortage first.")
        return dict(type="ir.actions.act_window", res_model=WIZARD, target="new", view_mode="form",
                    name="Approve Shortage", context={"default_review_id": review.id})

    def _gt_verify(self, approval=False):
        self = self._gt_clean()
        batch, moves = self._gt_current()
        review = batch.current_review_id
        if not review or (approval and review != approval):
            raise UserError("Reconcile serials again for the active supplier revision.")
        values = prepare(self, batch, moves, {})
        if values["blocking_count"]:
            codes = sorted({c for _, _, codes in values["evidence"]["issues"] for c in codes})
            raise UserError("Resolve blocking issues and reconcile again. " + ", ".join(codes[:6]))
        if values["fingerprint"] != review.fingerprint:
            raise UserError("Receipt changed. Reconcile serials again.")
        if not any(m.picked and m.quantity > 0 for m in self.move_ids if m.state not in ("cancel", "done")):
            raise UserError("Confirm at least one received unit before approval or validation.")
        if approval:
            if review.status != "approval" or values["status"] != "approval":
                raise UserError("Only a current shortage can be approved.")
        elif values["shortage"]:
            if review.status != "approved" or review.approval_fingerprint != review.fingerprint:
                raise UserError("Obtain manager shortage approval before validation.")
        elif review.status != "verified":
            raise UserError("Reconcile serials again.")
        return review


class Approval(models.TransientModel):
    _name = WIZARD
    _description = "Approve Receipt Shortage"

    review_id = fields.Many2one(REVIEW, required=True)
    picking_id = fields.Many2one(related="review_id.picking_id", compute_sudo=False)
    company_id = fields.Many2one(related="review_id.company_id", store=True)
    expected = fields.Integer(related="review_id.expected", compute_sudo=False)
    physical = fields.Integer(related="review_id.physical", compute_sudo=False)
    shortage = fields.Integer(related="review_id.shortage", compute_sudo=False)
    reason = fields.Text(required=True)

    def action_approve(self):
        self.ensure_one()
        self.check_access("read")
        if not self.env.user.has_group("stock.group_stock_manager"):
            raise AccessError("Inventory manager required.")
        self.review_id.check_access("read")
        if not self.reason.strip():
            raise UserError("Provide the reason for this shortage.")
        review = self.picking_id._gt_verify(self.review_id).sudo()
        review.write(dict(status="approved", approved_by_id=self.env.uid, reason=self.reason.strip(),
                          approved_at=fields.Datetime.now(), approval_fingerprint=review.fingerprint))
        review.batch_id.state = "approved"
        review.batch_id._event("Shortage approved")
        return {"type": "ir.actions.act_window_close"}
