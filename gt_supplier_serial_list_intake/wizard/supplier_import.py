from odoo.tools.binary import BinaryBytes
from odoo import api, fields, models
from odoo.exceptions import UserError

from ..services.files import MAX_BYTES, template


class SupplierImport(models.TransientModel):
    _name = "gt.supplier.serial.import.wizard"
    _description = "Import Supplier List"

    picking_id = fields.Many2one("stock.picking", required=True)
    company_id = fields.Many2one(related="picking_id.company_id", store=True)
    file_data = fields.Binary(attachment=False)
    filename = fields.Char()
    csv_template = fields.Binary(compute="_templates")
    xlsx_template = fields.Binary(compute="_templates")

    @api.constrains("file_data")
    def _check_size(self):
        for wizard in self:
            if wizard.file_data and len(wizard.file_data.content) > MAX_BYTES:
                raise UserError("File exceeds 5 MiB.")

    def _templates(self):
        self.csv_template = BinaryBytes(template("csv"))
        self.xlsx_template = BinaryBytes(template("xlsx"))

    def _download(self, kind):
        self.ensure_one()
        self.check_access("read")
        self.picking_id._gt_authorize()
        return dict(type="ir.actions.act_url", target="download",
                    url=f"/web/content/{self._name}/{self.id}/{kind}_template/SupplierList.{kind}?download=1")

    def action_csv(self):
        return self._download("csv")

    def action_xlsx(self):
        return self._download("xlsx")

    def action_import(self):
        self.ensure_one()
        self.check_access("read")
        if not self.file_data:
            raise UserError("Choose a supplier file.")
        filename = self.filename or self.file_data.filename or ""
        if len(filename) > 255 or any(c in filename for c in "/\\\r\n\0"):
            raise UserError("Use a simple filename up to 255 characters.")
        receipt = self.picking_id.with_context({}, allowed_company_ids=self.env.companies.ids)
        batch_id = receipt.env["gt.supplier.serial.batch"]._import_file(
            receipt, filename, self.file_data.content)
        return dict(type="ir.actions.act_window", res_model="gt.supplier.serial.batch",
                    view_mode="form", res_id=batch_id, target="current")
