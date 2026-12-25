from io import BytesIO
from zipfile import ZipFile
from unittest.mock import patch

from openpyxl import load_workbook
from odoo.exceptions import AccessError, UserError
from odoo.tests import tagged

from ..services.files import MAX_BYTES, template
from .common import IntakeCase, csv_file, receipt, xlsx_file

A = "LAPTOP-001"
B = "GT-B"


@tagged("post_install", "-at_install")
class TestIntake(IntakeCase):
    def ok(self, batch):
        self.assertEqual(batch.state, "preflight_ok", batch.line_ids.mapped("error_message"))

    def reject(self, data, name="list.csv"):
        with self.assertRaises(UserError):
            self.upload(data, filename=name)

    def test_01_installed(self):
        self.assertTrue(self.env.ref("gt_supplier_serial_list_intake.view_receipt_intake").active)
        self.assertTrue(self.pick.with_user(self.operator).gt_can_import)

    def test_02_csv(self):
        self.ok(self.submit())

    def test_03_multi(self):
        self.ok(self.upload(csv_file([(A, "1"), (B, "2")]), self.multi))

    def test_04_xlsx(self):
        self.ok(self.upload(xlsx_file([(A, "0001")]), filename="a.xlsx"))

    def test_05_bom(self):
        self.ok(self.upload(b"\xef\xbb\xbf" + csv_file([(A, "S")])))

    def test_06_semicolon(self):
        self.ok(self.upload(csv_file([(A, "s;3")], ";", (" internal reference ", "Serial No"))))

    def test_07_zero(self):
        self.assertEqual(self.submit(" 000.07-A ").line_ids.serial_number, "000.07-A")

    def test_08_numeric(self):
        line = self.upload(xlsx_file([(A, 123)]), filename="n.xlsx").line_ids
        self.assertEqual(line.raw_serial_number, "123")
        self.assertIn("invalid_serial", line.issue_codes)

    def test_09_headers(self):
        self.reject(b"SKU,Quantity\nx,1")

    def test_10_duplicate_headers(self):
        self.reject(b"SKU,Product Code,Serial\na,b,c")

    def test_11_empty(self):
        self.reject(b"")

    def test_12_malformed(self):
        self.reject(b'SKU,Serial\na,"b')

    def test_13_extension(self):
        for ext in ("xls", "xlsm", "txt"):
            self.reject(b"x", "test." + ext)

    def test_14_size(self):
        self.reject(b"x" * (MAX_BYTES + 1))

    def test_15_rows(self):
        self.reject(csv_file([(A, "0")] * 10001))

    def test_16_archive(self):
        f = BytesIO(template("xlsx"))
        with ZipFile(f, "a") as z:
            z.writestr("../bad.xml", "bad")
        self.reject(f.getvalue(), "bad.xlsx")

    def test_17_formula(self):
        self.reject(xlsx_file([(A, "=1+1")]), "a.xlsx")

    def test_18_missing_sku(self):
        self.assertIn("invalid_sku", self.submit(sku="").line_ids.issue_codes)

    def test_19_missing_serial(self):
        self.assertIn("invalid_serial", self.submit(serial="").line_ids.issue_codes)

    def test_20_unknown(self):
        self.assertIn("unknown_sku", self.submit(sku="GT-Z").line_ids.issue_codes)

    def test_21_ambiguous(self):
        self.assertIn("ambiguous_sku", self.submit(sku="GT-D").line_ids.issue_codes)

    def test_22_unexpected(self):
        self.assertIn("unexpected_product", self.submit(sku="GT-X").line_ids.issue_codes)

    def test_23_non_serial(self):
        self.assertIn("non_serial_product", self.submit(sku="GT-L").line_ids.issue_codes)

    def test_24_duplicates(self):
        result = self.upload(csv_file([(A, "X")] * 3))
        self.assertEqual((result.duplicate_groups, result.duplicate_rows, result.redundant_occurrences), (1, 3, 2))

    def test_25_same_serial(self):
        self.ok(self.upload(csv_file([(A, "1"), (B, "1")]), self.multi))

    def test_26_stock(self):
        self.assertEqual(self.submit("IN").existing_stock_conflict_rows, 1)

    def test_27_empty_lot(self):
        batch = self.submit("EMPTY")
        self.ok(batch)
        self.assertEqual(batch.line_ids.existing_lot_id, self.empty)

    def test_28_expected(self):
        self.assertEqual(self.submit().expected_serial_qty, 1)

    def test_29_multiple_moves(self):
        pick = receipt(self.env, self.vendor, [(self.a, 2), (self.a, 3)])
        batch = self.submit(pick=pick)
        self.assertEqual(batch.expected_serial_qty, 5)
        self.assertEqual(len(batch.line_ids.matched_move_ids), 2)

    def test_30_conversion(self):
        self.pick.move_ids.uom_id = self.env.ref("uom.product_uom_dozen")
        self.assertEqual(self.submit().expected_serial_qty, 12)

    def test_31_fraction(self):
        self.pick.move_ids.product_uom_qty = 1.5
        with self.assertRaisesRegex(UserError, "whole"):
            self.submit()

    def test_32_shortage(self):
        self.assertEqual(self.submit(pick=self.multi).supplier_declared_shortage_qty, 1)

    def test_33_excess(self):
        self.assertEqual(self.upload(csv_file([(A, "x"), (A, "X")])).supplier_declared_excess_qty, 1)

    def test_34_opposing(self):
        result = self.upload(csv_file([(A, "a"), (A, "b")]), self.multi)
        self.assertEqual((result.supplier_declared_shortage_qty, result.supplier_declared_excess_qty), (1, 1))
        self.assertEqual(result.state, "preflight_exception")

    def test_35_revision(self):
        first = self.submit()
        second = self.submit("002")
        self.assertEqual(second.previous_batch_id, first)
        self.assertEqual(first.state, "superseded")
        self.assertEqual(first.line_ids.raw_serial_number, "001")
        self.assertTrue(second.is_active_revision)

    def test_36_repeat(self):
        first = self.submit()
        self.assertEqual(first, self.submit())
        self.pick.move_ids.product_uom_qty = 2
        self.assertEqual(first, self.submit(" 001 "))
        self.assertEqual(first.supplier_declared_shortage_qty, 1)
        self.assertEqual(first.line_ids.raw_serial_number, "001")
        self.assertEqual(len(first.audit_ids), 3)

    def test_37_rollback(self):
        first = self.submit()
        self.reject(b"oops")
        self.assertTrue(first.is_active_revision)
        self.assertEqual(self.pick.gt_batch_ids, first)

    # T38 runs outside TransactionCase using independent committed cursors.
    def test_39_done(self):
        self.pick.move_ids.state = "done"
        with self.assertRaises(UserError):
            self.submit()

    def test_40_cancel(self):
        self.pick.action_cancel()
        with self.assertRaises(UserError):
            self.submit()

    def test_41_internal(self):
        wh = self.pick.picking_type_id.warehouse_id
        transfer = self.env["stock.picking"].create(dict(picking_type_id=wh.int_type_id.id,
            location_id=wh.lot_stock_id.id, location_dest_id=wh.lot_stock_id.id))
        with self.assertRaises(UserError):
            self.submit(pick=transfer)

    def test_42_unauthorized(self):
        with self.assertRaises(AccessError):
            self.submit(user=self.outsider)

    def test_43_company(self):
        with self.assertRaises(AccessError):
            self.submit().with_user(self.foreign).read(["name"])

    def test_44_line(self):
        with self.assertRaises(AccessError):
            self.submit().line_ids.with_user(self.foreign).read(["raw_sku"])

    def test_45_attachment(self):
        attachment = self.submit().source_attachment_id
        for user in (self.foreign, self.outsider):
            with self.assertRaises(AccessError):
                attachment.with_user(user).check_access("read")

    def test_46_mutation(self):
        batch = self.submit().with_user(self.operator)
        for rec, vals in [(batch, {"valid_rows": 42}), (batch.line_ids, {"raw_sku": "x"})]:
            with self.assertRaises(AccessError):
                rec.with_context(default_company_id=self.company_b.id).write(vals)
        with self.assertRaises(AccessError):
            batch.create({"name": "forged"})

    def test_47_cancel(self):
        batch = self.submit()
        with self.assertRaises(AccessError):
            batch.with_user(self.operator).action_cancel()
        batch.with_user(self.manager).action_cancel()
        self.assertEqual(batch.state, "cancelled")
        with self.assertRaises(UserError):
            batch.with_user(self.manager).action_cancel()

    def test_48_evidence(self):
        batch = self.submit().with_user(self.manager)
        attachment = batch.source_attachment_id
        self.assertEqual(attachment.raw.content, csv_file([(A, "001")]))
        self.assertFalse(attachment.public)
        with self.assertRaises(AccessError):
            attachment.write({"public": True})
        for obj in (batch, batch.line_ids, attachment):
            with self.assertRaises(AccessError):
                obj.unlink()

    def test_49_stock_lot(self):
        before = self.snapshot()
        self.submit()
        self.assertEqual(before["stock.lot"], self.snapshot()["stock.lot"])

    def test_50_stock_move_line(self):
        before = self.snapshot()
        self.submit()
        self.assertEqual(before["stock.move.line"], self.snapshot()["stock.move.line"])

    def test_51_stock_quant(self):
        before = self.snapshot()
        self.submit()
        self.assertEqual(before["stock.quant"], self.snapshot()["stock.quant"])

    def test_52_unrelated(self):
        pick = receipt(self.env, self.vendor, [(self.plain, 2)])
        self.submit()
        self.assertFalse(pick.gt_can_import)
        pick.move_ids.quantity = 2
        pick.move_ids.picked = True
        pick.button_validate()
        self.assertEqual(pick.state, "done")

    def test_53_mixed(self):
        pick = receipt(self.env, self.vendor, [(self.a, 1), (self.plain, 5), (self.lot, 3)])
        self.ok(self.submit(pick=pick))

    def test_54_partial(self):
        pick = receipt(self.env, self.vendor, [(self.a, 10)])
        pick.move_ids.product_uom_qty = 4
        self.assertEqual(self.submit(pick=pick).expected_serial_qty, 4)
        self.assertEqual(pick.move_ids.purchase_line_id.product_qty, 10)

    def test_55_scale(self):
        for size in (1000, 5000):
            self.pick.move_ids.product_uom_qty = size
            batch = self.upload(csv_file((A, f"L{i}") for i in range(size)))
            self.ok(batch)
            self.assertEqual(len(batch.line_ids), size)

    def test_open_receipt(self):
        other = receipt(self.env, self.vendor, [(self.a, 1)])
        line = other.move_line_ids[:1]
        if line:
            line.lot_name = "OPEN"
        else:
            self.env["stock.move.line"].create(dict(move_id=other.move_ids.id, picking_id=other.id,
                product_id=self.a.id, quantity=1, lot_name="OPEN", location_id=other.location_id.id,
                location_dest_id=other.location_dest_id.id))
        self.assertIn("open_receipt", self.submit("OPEN").line_ids.issue_codes)

    def test_late_rollback(self):
        original = self.submit()
        with patch.object(type(self.env["gt.supplier.serial.line"]), "create", side_effect=UserError("late")):
            with self.assertRaisesRegex(UserError, "late"):
                self.submit("new")
        self.assertEqual(self.pick.gt_batch_ids, original)
        self.assertTrue(original.is_active_revision)

    def test_multiple_issues(self):
        result = self.upload(csv_file([("GT-Z", "one")] * 2 + [(A, "bad\t"), (A, "a" * 256)]))
        self.assertEqual(result.invalid_rows, 4)
        self.assertEqual(result.duplicate_rows, 2)
        self.assertEqual(result.unknown_sku_rows, 2)
        self.assertEqual(result.line_ids[0].issue_codes, "unknown_sku,duplicate")

    def test_shared_lot(self):
        self.stocked.company_id = False
        self.assertEqual(self.submit("IN").existing_stock_conflict_rows, 1)

    def test_template_round_trip(self):
        book = load_workbook(BytesIO(template("xlsx")))
        sheet = book.active
        self.assertEqual(sheet["B2"].number_format, "@")
        sheet["A2"], sheet["B2"] = A, "000002"
        stream = BytesIO()
        book.save(stream)
        self.ok(self.upload(stream.getvalue(), filename="template.xlsx"))
        book.create_sheet("Other")
        stream = BytesIO()
        book.save(stream)
        book.close()
        self.reject(stream.getvalue(), "two.xlsx")

    def test_foreign_product(self):
        self.env["product.product"].create(dict(name="Foreign", company_id=self.company_b.id,
                                                default_code="GT-F"))
        self.assertEqual(self.submit(sku="GT-F").unknown_sku_rows, 1)

    def test_standalone_actions(self):
        result = self.submit()
        with self.assertRaises(AccessError):
            result.with_user(self.outsider).action_source()
        with self.assertRaises(AccessError):
            self.pick.with_user(self.foreign).action_gt_import()
        with self.assertRaises(AccessError):
            result.with_user(self.manager).write({"state": "cancelled"})

    def test_demo(self):
        pick = receipt(self.env, self.vendor, [(self.a, 100)])
        before = self.snapshot()
        rows = [(A, f"SN{i:06d}") for i in range(1, 101)]
        first = self.upload(csv_file(rows[:-1] + [rows[-2]]), pick)
        self.assertEqual((first.total_rows, first.unique_supplier_serial_qty, first.duplicate_rows,
                          first.redundant_occurrences, first.supplier_declared_shortage_qty), (100, 99, 2, 1, 1))
        self.assertEqual(first.state, "preflight_exception")
        self.assertEqual(before, self.snapshot())
        second = self.upload(csv_file(rows), pick)
        self.ok(second)
        self.assertEqual(second.previous_batch_id, first)
        self.assertEqual(first.state, "superseded")
        self.assertEqual((second.unique_supplier_serial_qty, second.duplicate_rows,
                          second.supplier_declared_shortage_qty, second.supplier_declared_excess_qty), (100, 0, 0, 0))
        self.assertNotEqual(pick.state, "done")
        self.assertEqual(before, self.snapshot())
