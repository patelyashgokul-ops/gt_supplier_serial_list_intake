import hashlib
import json
import logging
from time import perf_counter

from psycopg2.errors import LockNotAvailable, UniqueViolation

from odoo.tools.binary import BinaryBytes
from odoo import api, fields, models
from odoo.exceptions import AccessError, UserError

from ..services.files import parse
from ..services.preflight import evaluate

_logger = logging.getLogger(__name__)


class Evidence(models.AbstractModel):
    _name = "gt.supplier.serial.evidence"
    _description = "Receipt Evidence"
    _check_company_auto = True

    company_id = fields.Many2one("res.company", required=True, index=True)
    picking_id = fields.Many2one("stock.picking", string="Receipt", required=True, index=True,
                                 check_company=True, ondelete="restrict")

    @api.model
    def _access_domain(self, operation):
        return super()._access_domain(operation) & fields.Domain(
            "picking_id", "any", self.env["stock.picking"]._access_domain("read"))


class Batch(models.Model):
    _name = "gt.supplier.serial.batch"
    _inherit = "gt.supplier.serial.evidence"
    _description = "Supplier Serial Intake"
    _order = "revision_number desc, id desc"

    _revision = models.Constraint("UNIQUE(picking_id, revision_number)", "Revision already used.")
    _one_active = models.UniqueIndex("(picking_id) WHERE is_active_revision", "Active intake exists.")
    _active_state = models.Constraint(
        "CHECK (is_active_revision = (state IN ('preflight_ok','preflight_exception','required','exception','approval','verified','approved')))",
        "Invalid revision status.")

    name = fields.Char(required=True)
    partner_id = fields.Many2one("res.partner", string="Supplier", check_company=True, required=True, ondelete="restrict")
    purchase_reference = fields.Char()
    revision_number = fields.Integer(required=True)
    previous_batch_id = fields.Many2one("gt.supplier.serial.batch", check_company=True, ondelete="restrict")
    state = fields.Selection([
        ("draft", "Draft"), ("imported", "Imported"), ("preflight_ok", "Preflight OK"),
        ("preflight_exception", "Preflight exception"), ("superseded", "Superseded"),
        ("cancelled", "Cancelled"), ("required", "Reconciliation required"), ("exception", "Reconciliation exception"), ("approval", "Shortage approval required"), ("approved", "Shortage approved"), ("verified", "Verified"), ("completed", "Completed")], required=True)
    is_active_revision = fields.Boolean()
    original_filename = fields.Char(required=True)
    source_attachment_id = fields.Many2one("ir.attachment", ondelete="restrict", check_company=True)
    source_file_hash = fields.Char(required=True)
    canonical_content_hash = fields.Char(required=True)
    result_hash = fields.Char()
    imported_by_id = fields.Many2one("res.users", required=True, ondelete="restrict")
    imported_at = fields.Datetime(required=True)
    checked_by_id = fields.Many2one("res.users", required=True, ondelete="restrict")
    checked_at = fields.Datetime(required=True)
    total_rows = fields.Integer()
    valid_rows = fields.Integer()
    invalid_rows = fields.Integer()
    duplicate_rows = fields.Integer()
    unknown_sku_rows = fields.Integer()
    ambiguous_sku_rows = fields.Integer()
    unexpected_product_rows = fields.Integer()
    non_serial_product_rows = fields.Integer()
    existing_stock_conflict_rows = fields.Integer()
    duplicate_groups = fields.Integer()
    redundant_occurrences = fields.Integer()
    expected_serial_qty = fields.Integer("Expected units")
    unique_supplier_serial_qty = fields.Integer("Unique declared")
    supplier_declared_shortage_qty = fields.Integer("Supplier-declared shortage")
    supplier_declared_excess_qty = fields.Integer("Supplier-declared excess")
    error_summary = fields.Text()
    line_ids = fields.One2many("gt.supplier.serial.line", "batch_id")
    detail_ids = fields.One2many("gt.supplier.serial.detail", "batch_id")
    audit_ids = fields.One2many("gt.supplier.serial.event", "batch_id")
    revision_ids = fields.One2many(related="picking_id.gt_batch_ids", compute_sudo=False)

    def _event(self, message, snapshot=False):
        self.env["gt.supplier.serial.event"].create({
            "batch_id": self.id, "picking_id": self.picking_id.id, "company_id": self.company_id.id,
            "message": message, "snapshot": snapshot, "actor_id": self.env.uid})

    def _close(self, state):
        if not self.is_active_revision or state not in ("superseded", "cancelled"):
            raise UserError("Only an active intake can be closed.")
        self._invalidate_review(state.capitalize())
        self.write({"state": state, "is_active_revision": False})
        # Release the partial unique index entry before inserting its replacement.
        self.flush_recordset(["is_active_revision", "state"])
        self._event(state.capitalize())

    def action_cancel(self):
        self.ensure_one()
        self.check_access("read")
        if not self.env.user.has_group("stock.group_stock_manager"):
            raise AccessError("An inventory manager is required.")
        try:
            with self.env.cr.savepoint():
                self.picking_id._gt_lock()
                self.picking_id._gt_authorize()
                self.with_context({}).sudo()._close("cancelled")
        except LockNotAvailable as exc:
            raise UserError("Receipt intake is busy. Refresh and retry.") from exc

    def action_source(self):
        self.ensure_one()
        self.check_access("read")
        self.source_attachment_id.check_access("read")
        return dict(type="ir.actions.act_url", target="download",
                    url=f"/web/content/{self.source_attachment_id.id}?download=1")

    def action_lines(self):
        self.ensure_one()
        self.check_access("read")
        return dict(type="ir.actions.act_window", name=self.name, res_model="gt.supplier.serial.line",
                    view_mode="list,form", domain=[("batch_id", "=", self.id)])

    @api.model
    def _import_file(self, picking, filename, data):
        start = perf_counter()
        moves = picking._gt_authorize()
        timings = {}
        then = perf_counter()
        rows, canonical = parse(filename, data)
        timings["parse"] = perf_counter() - then
        try:
            with self.env.cr.savepoint():
                picking._gt_lock()
                picking._gt_mark()
                batch = self._activate(picking, moves, filename, data, rows, canonical, timings)
        except (UniqueViolation, LockNotAvailable) as exc:
            raise UserError("Receipt intake changed concurrently. Refresh and retry.") from exc
        timings["overall"] = perf_counter() - start
        _logger.info("Preflight rows=%d seconds=%s", len(rows), {k: round(v, 4) for k, v in timings.items()})
        return batch.id

    @api.model
    def _activate(self, picking, moves, filename, data, rows, canonical, timings):
        previous = self.search([("picking_id", "=", picking.id)], limit=1)
        repeat = previous.is_active_revision and previous.canonical_content_hash == canonical
        if repeat:
            if previous.partner_id != picking.partner_id:
                raise UserError("Supplier changed. Cancel the prior intake before reimporting.")
            # Canonical equivalents can differ in raw whitespace, format or row numbers.
            rows, _ = parse(previous.original_filename, previous.source_attachment_id.raw.content)
        result, lines, details = evaluate(picking, moves, rows, timings)
        digest = hashlib.sha256(json.dumps([result, lines, details], sort_keys=True).encode()).hexdigest()
        then = perf_counter()
        company = picking.company_id.id
        scope = dict(company_id=company, picking_id=picking.id)
        stamp = dict(checked_by_id=self.env.uid, checked_at=fields.Datetime.now())
        # Only evidence writes use elevation. Drop RPC defaults and retain the real actor.
        service = self.with_context({}, allowed_company_ids=[company]).sudo()
        if repeat:
            batch = service.browse(previous.id)
            batch.write(stamp)
            if batch.result_hash == digest:
                batch._event("Rechecked without changes")
                return batch
            # Original findings remain in the immutable event snapshot.
            batch._invalidate_review("Preflight changed")
            batch.line_ids.unlink()
            batch.detail_ids.unlink()
            batch.write(dict(result, result_hash=digest))
        else:
            if previous.is_active_revision:
                service.browse(previous.id)._close("superseded")
            revision = (previous.revision_number or 0) + 1
            batch = service.create(dict(
                result, **scope, **stamp, result_hash=digest, name=f"{picking.name} / R{revision}",
                partner_id=picking.partner_id.id, revision_number=revision, previous_batch_id=previous.id,
                purchase_reference=", ".join(moves.purchase_line_id.order_id.mapped("name")),
                imported_by_id=self.env.uid, imported_at=stamp["checked_at"], is_active_revision=True,
                original_filename=filename, source_file_hash=hashlib.sha256(data).hexdigest(),
                canonical_content_hash=canonical))
            batch.source_attachment_id = service.env["ir.attachment"].create(dict(
                name=filename, raw=BinaryBytes(data), public=False, company_id=company,
                res_model=self._name, res_id=batch.id, mimetype="application/octet-stream"))
        scope["batch_id"] = batch.id
        for model, records in (("line", lines), ("detail", details)):
            service.env["gt.supplier.serial." + model].create([dict(v, **scope) for v in records])
        batch._event("Rechecked" if repeat else "Imported",
                     json.dumps(dict(summary=result, lines=lines, products=details)))
        timings["create"] = perf_counter() - then
        return batch


class Line(models.Model):
    _name = "gt.supplier.serial.line"
    _inherit = "gt.supplier.serial.evidence"
    _description = "Supplier Serial Row"
    _order = "source_row_number"
    _rec_name = "serial_number"

    batch_id = fields.Many2one("gt.supplier.serial.batch", required=True, check_company=True, index=True, ondelete="cascade")
    source_row_number = fields.Integer()
    raw_sku = fields.Text("Source SKU")
    raw_serial_number = fields.Text("Source serial")
    normalized_sku = fields.Char(index=True)
    serial_number = fields.Char(index=True)
    product_id = fields.Many2one("product.product", check_company=True, index=True)
    matched_move_ids = fields.Many2many("stock.move", check_company=True)
    existing_lot_id = fields.Many2one("stock.lot", check_company=True)
    validation_status = fields.Selection([("valid", "Valid"), ("invalid", "Invalid")])
    issue_codes = fields.Char()
    error_message = fields.Text()
    is_duplicate = fields.Boolean()
    is_unknown_sku = fields.Boolean()
    is_ambiguous_sku = fields.Boolean()
    is_unexpected_product = fields.Boolean()
    is_non_serial_product = fields.Boolean()
    has_existing_stock_conflict = fields.Boolean()


class Detail(models.Model):
    _name = "gt.supplier.serial.detail"
    _inherit = "gt.supplier.serial.evidence"
    _description = "Supplier Declaration by Product"
    _rec_name = "product_id"

    batch_id = fields.Many2one("gt.supplier.serial.batch", required=True, check_company=True, index=True, ondelete="cascade")
    product_id = fields.Many2one("product.product", check_company=True, required=True)
    expected = fields.Integer()
    supplied = fields.Integer("File rows")
    unique_qty = fields.Integer("Unique declared")
    eligible = fields.Integer("Valid unique")
    invalid = fields.Integer("Invalid rows")
    shortage = fields.Integer("Supplier-declared shortage")
    excess = fields.Integer("Supplier-declared excess")


class Event(models.Model):
    _name = "gt.supplier.serial.event"
    _inherit = "gt.supplier.serial.evidence"
    _description = "Supplier Preflight Audit"
    _order = "id desc"
    _rec_name = "message"

    batch_id = fields.Many2one("gt.supplier.serial.batch", required=True, check_company=True, index=True, ondelete="cascade")
    actor_id = fields.Many2one("res.users", required=True, ondelete="restrict")
    message = fields.Char()
    snapshot = fields.Text()

