import csv
import io

from openpyxl import Workbook

from odoo.tools.binary import BinaryBytes
from odoo import Command, fields
from odoo.tests.common import TransactionCase, new_test_user


def csv_file(rows, separator=",", header=("SKU", "Serial Number")):
    out = io.StringIO()
    writer = csv.writer(out, delimiter=separator)
    writer.writerow(header)
    writer.writerows(rows)
    return out.getvalue().encode()


def xlsx_file(rows):
    stream = io.BytesIO()
    workbook = Workbook()
    sheet = workbook.active
    sheet.title = "Supplier List"
    sheet.append(["SKU", "Serial Number"])
    for row in rows:
        sheet.append(row)
    workbook.save(stream)
    workbook.close()
    return stream.getvalue()


def receipt(env, vendor, items):
    order = env["purchase.order"].create(dict(
        partner_id=vendor.id, order_line=[
            Command.create(dict(name=p.name, product_id=p.id, product_qty=q,
                                uom_id=p.uom_id.id, price_unit=10, date_planned=fields.Datetime.now()))
            for p, q in items]))
    order.button_confirm()
    return order.picking_ids


class IntakeCase(TransactionCase):
    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        env = cls.env
        cls.company_a = env.company
        cls.company_b = env["res.company"].create({"name": "GT B"})
        cls.operator = new_test_user(env, "gt175op", "stock.group_stock_user")
        cls.manager = new_test_user(env, "gt175mgr", "stock.group_stock_manager")
        cls.outsider = new_test_user(env, "gt175out")
        cls.foreign = new_test_user(env, "gt175other", "stock.group_stock_user",
                                    company_id=cls.company_b.id, company_ids=[Command.set(cls.company_b.ids)])
        cls.vendor = env["res.partner"].create({"name": "GT Vendor", "supplier_rank": 1})
        cls.a, cls.b, cls.lot, cls.plain, cls.extra, cls.d1, cls.d2 = env["product.product"].create([
            dict(name=code, default_code=code, tracking=tracking, is_storable=True)
            for code, tracking in [("LAPTOP-001", "serial"), ("GT-B", "serial"), ("GT-L", "lot"),
                                   ("GT-N", False), ("GT-X", "serial"), ("GT-D", "serial"), ("GT-D", "serial")]])
        cls.pick = receipt(env, cls.vendor, [(cls.a, 1)])
        cls.multi = receipt(env, cls.vendor, [(cls.a, 1), (cls.b, 1)])
        cls.batch = env["gt.supplier.serial.batch"]
        cls.stocked, cls.empty = env["stock.lot"].create([
            dict(name=n, product_id=cls.a.id, company_id=env.company.id) for n in ("IN", "EMPTY")])
        env["stock.quant"]._update_available_quantity(cls.a, cls.pick.location_dest_id, 1, lot_id=cls.stocked)

    def upload(self, data, pick=None, filename="list.csv", user=None):
        wizard = self.env["gt.supplier.serial.import.wizard"].with_user(user or self.operator).create(
            dict(picking_id=(pick or self.pick).id, file_data=BinaryBytes(data), filename=filename))
        return self.batch.browse(wizard.action_import()["res_id"])

    def submit(self, serial="001", sku="LAPTOP-001", **kwargs):
        return self.upload(csv_file([(sku, serial)]), **kwargs)

    def snapshot(self):
        self.env.flush_all()
        result = {}
        for model in ("stock.lot", "stock.move.line", "stock.quant", "stock.move", "purchase.order.line"):
            self.env.cr.execute("SELECT * FROM " + model.replace(".", "_") + " ORDER BY id")
            result[model] = self.env.cr.fetchall()
        return result

