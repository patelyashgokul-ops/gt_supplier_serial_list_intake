from odoo import api, fields, models
from odoo.exceptions import AccessError, UserError


class Picking(models.Model):
    _inherit = "stock.picking"

    gt_batch_ids = fields.One2many("gt.supplier.serial.batch", "picking_id", groups="stock.group_stock_user")
    gt_can_import = fields.Boolean(compute="_compute_gt_intake", groups="stock.group_stock_user")
    gt_revision_count = fields.Integer(compute="_compute_gt_intake", groups="stock.group_stock_user")
    gt_summary = fields.Char(compute="_compute_gt_intake", groups="stock.group_stock_user")

    def _gt_moves(self):
        if (self.state not in ("assigned", "waiting", "confirmed")
                or self.picking_type_id.code != "incoming" or not self.partner_id
                or self.location_id.usage != "supplier" or self.location_dest_id.usage != "internal"):
            return self.env["stock.move"]
        return self.move_ids.filtered(lambda m: (
            m.state not in ("draft", "cancel", "done") and m.purchase_line_id
            and m.purchase_line_id.order_id.partner_id.commercial_partner_id == self.partner_id.commercial_partner_id
            and m.purchase_line_id.product_id == m.product_id and m.product_id.tracking == "serial"
            and m.location_id.usage == "supplier" and m.location_dest_id.usage == "internal"))

    def _gt_authorize(self):
        self.ensure_one()
        self.check_access("read")
        if not self.env.user.has_group("stock.group_stock_user") or self.company_id not in self.env.companies:
            raise AccessError("Inventory access in the receipt company is required.")
        moves = self._gt_moves()
        if not moves:
            raise UserError("Choose an open incoming purchase receipt with serial-tracked products.")
        return moves

    def _gt_lock(self):
        self.ensure_one()
        self.check_access("read")
        # Compatible with the key-share locks from concurrent wizard foreign keys.
        self.env.cr.execute(
            "SELECT id FROM stock_picking WHERE id = %s FOR NO KEY UPDATE NOWAIT",
            [self.id], log_exceptions=False)
        if not self.env.cr.fetchone():
            raise UserError("Receipt no longer exists.")

        # Publish a new row version even when only child rows changed.
        self.env.cr.execute("UPDATE stock_picking SET gt_required=gt_required WHERE id=%s", [self.id])
        self.env.cr.execute("SELECT id FROM stock_picking_type WHERE id=%s FOR SHARE", [self.picking_type_id.id])

    @api.depends("state", "partner_id", "move_ids.product_id", "move_ids.state",
                 "gt_batch_ids.state", "gt_batch_ids.error_summary")
    def _compute_gt_intake(self):
        for receipt in self:
            receipt.gt_can_import = bool(receipt._gt_moves())
            receipt.gt_revision_count = len(receipt.gt_batch_ids)
            active = receipt.gt_batch_ids.filtered("is_active_revision")
            receipt.gt_summary = ("%s · %s" % (
                dict(active._fields["state"].selection)[active.state], active.error_summary)
                if active else False)

    def action_gt_import(self):
        self._gt_authorize()
        return dict(type="ir.actions.act_window", name="Import Supplier List", target="new",
                    res_model="gt.supplier.serial.import.wizard", view_mode="form",
                    context={"default_picking_id": self.id})

    def action_gt_history(self):
        self.ensure_one()
        self.check_access("read")
        self.env["gt.supplier.serial.batch"].check_access("read")
        return dict(type="ir.actions.act_window", name="Supplier Serial Intake",
                    res_model="gt.supplier.serial.batch", view_mode="list,form",
                    domain=[("picking_id", "=", self.id)])

