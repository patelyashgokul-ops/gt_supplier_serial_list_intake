from unittest.mock import patch

from odoo import Command
from odoo.tests.common import new_test_user
from odoo.exceptions import AccessError, UserError
from odoo.tests import tagged

from .common import IntakeCase, csv_file, receipt
from ..models.review import REVIEW, WIZARD

SKU = "LAPTOP-001"


@tagged("post_install", "-at_install")
class TestReview(IntakeCase):
    def observe(self, move, names, picked=True):
        move.move_line_ids.unlink()
        return self.env["stock.move.line"].create([
            dict(move_id=move.id, picking_id=move.picking_id.id, product_id=move.product_id.id,
                 uom_id=move.product_id.uom_id.id, location_id=move.location_id.id,
                 location_dest_id=move.location_dest_id.id, quantity=1, picked=picked, lot_name=n)
            for n in names])

    def review(self, p):
        action = p.with_user(self.operator).action_gt_reconcile()
        return self.env[REVIEW].browse(action["res_id"])

    def approve(self, r, reason="Delivery short", user=None):
        self.env[WIZARD].with_user(user or self.manager).create(
            dict(review_id=r.id, reason=reason)).action_approve()

    def test_laptops(self):
        p = receipt(self.env, self.vendor, [(self.a, 100)])
        po = p.move_ids.purchase_line_id
        po.price_unit = 600
        names = ["SN%06d" % i for i in range(1, 101)]
        first = self.upload(csv_file([(SKU, n) for n in names[:-1]+[names[-2]]]), p)
        self.assertEqual((first.total_rows, first.unique_supplier_serial_qty, first.duplicate_rows,
                          first.redundant_occurrences, first.supplier_declared_shortage_qty), (100,99,2,1,1))
        lines = self.observe(p.move_ids, names[:98])
        with self.assertRaises(UserError):
            p.button_validate()
        r = self.review(p)
        with self.assertRaises(UserError):
            self.approve(r)
        second = self.upload(csv_file([(SKU, n) for n in names]), p)
        self.assertEqual(first.state, "superseded")
        self.assertEqual(second.previous_batch_id, first)
        r = self.review(p)
        self.assertEqual((r.expected, r.declared, r.physical, r.matched, r.missing, r.unexpected,
                          r.shortage, r.excess), (100,100,98,98,2,0,2,0))
        self.assertEqual([n for _, n, s in r.evidence["results"] if s == "Missing"], names[-2:])
        with self.assertRaises(AccessError):
            self.approve(r, user=self.operator)
        with self.assertRaises(UserError):
            p.button_validate()
        reason = "Supplier delivered 98 of 100 laptops. Remaining two units will be received in the next shipment."
        self.approve(r, reason)
        self.assertEqual(r.approved_by_id, self.manager)
        lines[0].lot_name = "SN999999"
        self.assertEqual(r.status, "invalid")
        with self.assertRaises(UserError):
            p.button_validate()
        self.assertEqual(self.review(p).unexpected, 1)
        lines[0].lot_name = names[0]
        fresh = self.review(p)
        self.assertNotEqual(r, fresh)
        self.assertEqual(r.reason, reason)
        self.approve(fresh, reason)
        action = p.with_user(self.operator).button_validate()
        self.assertEqual(action["res_model"], "stock.backorder.confirmation")
        self.assertEqual(fresh.status, "approved")
        self.env[action["res_model"]].with_user(self.operator).with_context(
            action["context"]).create({}).process()
        self.assertEqual(p.state, "done")
        self.assertEqual(fresh.status, "completed")
        self.assertEqual(po.qty_received, 98)
        quants = self.env["stock.quant"].search([("lot_id", "in", p.move_line_ids.lot_id.ids),
                                                  ("location_id", "=", p.location_dest_id.id)])
        self.assertEqual(sum(quants.mapped("quantity")), 98)
        self.assertEqual(sorted(quants.lot_id.mapped("name")), names[:98])
        bo = p.backorder_ids
        self.assertEqual(bo.move_ids.product_uom_qty, 2)
        self.assertTrue(bo.gt_required)
        self.assertFalse(bo.gt_reviews)
        with self.assertRaises(UserError):
            bo.button_validate()

    def ready(self, qty=1):
        p = self.pick
        p.move_ids.product_uom_qty = qty
        self.submit()
        line = self.observe(p.move_ids, ["001"])
        return p, line, self.review(p)

    def test_match(self):
        p, line, r = self.ready()
        self.assertEqual(r.status, "verified")
        self.assertEqual(r.evidence["results"], [[self.a.id, "001", "Matched"]])
        p.note = "Unload dock 3"
        self.assertEqual(self.review(p), r)
        self.assertEqual(r.status, "verified")
        p.button_validate()
        self.assertEqual(line.lot_id.name, "001")
        self.assertEqual(r.status, "completed")
        with self.assertRaises(AccessError):
            r.with_user(self.manager).unlink()
        with self.assertRaises(UserError):
            line.quantity = 2

    def test_invalid_operations(self):
        p, line, r = self.ready()
        for vals, code in [
                (dict(lot_name="009"), "unexpected_physical_serial"),
                (dict(lot_name=False), "physical_serial_missing"),
                (dict(lot_name="001", quantity=2), "invalid_serial_quantity"),
                (dict(quantity=1, lot_id=self.empty.id, lot_name="001"), "invalid_product_lot")]:
            line.write(vals)
            r = self.review(p)
            self.assertIn(code, str(r.evidence["issues"]))
            with self.assertRaises(UserError):
                self.approve(r)
        self.observe(p.move_ids, ["001", "001"])
        r = self.review(p)
        self.assertEqual((r.physical, r.duplicates, r.status), (1, 1, "exception"))
        with self.assertRaises(UserError):
            p.button_validate()

    def test_products(self):
        p = self.multi
        self.upload(csv_file([(SKU, "A"), ("GT-B", "A")]), p)
        for move in p.move_ids:
            self.observe(move, ["A"])
        self.assertEqual(self.review(p).matched, 2)
        a, b = p.move_ids
        self.observe(a, ["A"], picked=False)
        self.observe(b, ["A", "B"])
        r = self.review(p)
        self.assertEqual((r.physical, r.shortage, r.excess, r.unexpected), (2, 1, 1, 1))
        with self.assertRaises(UserError):
            self.approve(r)
        self.observe(b, ["A"])
        r = self.review(p)
        self.assertEqual((r.shortage, r.missing, r.declared_shortage), (1, 1, 0))
        self.approve(r)
        p.with_context(skip_backorder=True).button_validate()
        self.assertTrue(p.backorder_ids.gt_required)

    def test_multiple_moves(self):
        p = receipt(self.env, self.vendor, [(self.a, 1), (self.a, 1)])
        self.upload(csv_file([(SKU, "A"), (SKU, "B")]), p)
        for move, name in zip(p.move_ids, "AB"):
            self.observe(move, [name])
        self.assertEqual(self.review(p).matched, 2)

    def test_uom(self):
        p, line, r = self.ready()
        line.uom_id = self.env.ref("uom.product_uom_dozen")
        line.quantity = 1
        r = self.review(p)
        self.assertIn("invalid_serial_quantity", str(r.evidence["issues"]))
        self.assertEqual(r.evidence["operations"][0][5], 12)

    def test_conflict(self):
        p, line, r = self.ready(2)
        self.assertEqual((r.shortage, r.declared_shortage, r.missing), (1, 1, 0))
        with self.assertRaises(UserError):
            self.approve(r, "  ")
        lot = self.env["stock.lot"].create(dict(name="001", product_id=self.a.id))
        self.env["stock.quant"]._update_available_quantity(self.a, p.location_dest_id, 1, lot_id=lot)
        with self.assertRaises(UserError):
            self.approve(r)
        self.assertEqual(self.review(p).status, "exception")

    def test_declared_excess(self):
        p, line, r = self.ready()
        self.upload(csv_file([(SKU, "001"), (SKU, "002")]))
        r = self.review(p)
        self.assertEqual(r.declared_excess, 1)
        with self.assertRaises(UserError):
            self.approve(r)

    def test_zero(self):
        self.submit()
        self.pick.move_line_ids.picked = False
        r = self.review(self.pick)
        self.assertEqual(r.physical, 0)
        with self.assertRaises(UserError):
            self.approve(r)
        with self.assertRaises(UserError):
            self.pick.with_context(skip_sanity_check=True).button_validate()

    def test_invalidation(self):
        p, line, r = self.ready(2)
        for change in [lambda: line.write({"quantity": 2}), lambda: line.unlink(),
                       lambda: self.submit("new"), lambda: p.move_ids.write({"product_uom_qty": 4}),
                       lambda: line.copy({"lot_name": "more"}), lambda: line.write({"picked": False}),
                       lambda: p.move_ids.write({"product_id": self.b.id})]:
            with self.env.cr.savepoint() as sp:
                self.approve(r)
                change()
                self.assertEqual(r.status, "invalid")
                self.assertTrue(r.approved_by_id)
                with self.assertRaises(UserError):
                    p.button_validate()
                sp.rollback()

    def test_policy(self):
        p = self.pick
        t = p.picking_type_id
        policy = dict(gt_require_supplier_serial_verification=True)
        with self.assertRaises(AccessError):
            t.with_user(self.operator).write(policy)
        t.with_user(self.manager).write(policy)
        for fn in [p.with_context(skip_sanity_check=True, skip_backorder=True, gt_bypass=True).button_validate,
                   p._action_done, p.move_ids._action_done, p.move_line_ids._action_done]:
            with self.assertRaises(UserError):
                fn()
        t.with_user(self.manager).gt_require_supplier_serial_verification = False
        self.assertTrue(p.gt_required)
        with self.assertRaises(UserError):
            p.button_validate()
        p.action_cancel()
        self.assertEqual(p.state, "cancel")

    def test_permissions(self):
        p, line, r = self.ready(2)
        for user in (self.operator, self.manager):
            with self.assertRaises(AccessError):
                r.with_user(user).write(dict(status="approved", reason="override"))
            with self.assertRaises(AccessError):
                p.with_user(user).gt_required = False
        for user in (self.foreign, self.outsider):
            with self.assertRaises(AccessError):
                p.with_user(user).action_gt_reconcile()
            with self.assertRaises(AccessError):
                p.with_user(user).action_gt_approve()
            with self.assertRaises(AccessError):
                r.with_user(user).read(["evidence"])
            with self.assertRaises(AccessError):
                r.batch_id.with_user(user).action_source()
        r.batch_id.with_user(self.manager).action_cancel()
        with self.assertRaises(UserError):
            p.button_validate()

    def test_no_backorder(self):
        p, line, r = self.ready(2)
        self.approve(r)
        action = p.button_validate()
        self.env[action["res_model"]].with_context(action["context"]).create({}).process_cancel_backorder()
        self.assertFalse(p.backorder_ids)
        self.assertEqual(r.outcome, "Remaining demand cancelled")
        self.assertEqual(p.move_ids.purchase_line_id.qty_received, 1)

    def test_plain_remainder(self):
        p = receipt(self.env, self.vendor, [(self.a, 1), (self.plain, 2)])
        self.submit(pick=p)
        self.observe(p._gt_moves(), ["001"])
        (p.move_ids - p._gt_moves()).move_line_ids.unlink()
        self.assertEqual(self.review(p).status, "verified")
        p.with_context(skip_backorder=True).button_validate()
        self.assertFalse(p.backorder_ids.gt_required)
        self.assertFalse(p.backorder_ids._gt_protected())

    def test_rollback(self):
        p, line, r = self.ready()
        for model, method in [(type(self.env["stock.move.line"]), "_action_done"),
                              (type(p), "_gt_complete")]:
            with patch.object(model, method, side_effect=UserError("late")):
                with self.assertRaisesRegex(UserError, "late"):
                    p._action_done()
            self.assertEqual(r.status, "verified")
            self.assertFalse(line.lot_id)
            self.assertNotEqual(p.state, "done")

    def test_cross_company_manager(self):
        p, line, r = self.ready(2)
        other = new_test_user(self.env, "gtmanagerother", "stock.group_stock_manager",
                              company_id=self.company_b.id, company_ids=[Command.set(self.company_b.ids)])
        with self.assertRaises(AccessError):
            self.approve(r, user=other)
        with self.assertRaises(AccessError):
            p.with_user(other).action_gt_approve()
        second = self.multi
        self.submit("second", pick=second)
        with self.assertRaises(UserError):
            second.with_user(self.manager)._gt_verify(r)
        self.assertFalse(r.approved_by_id)

    def test_post_completion_mismatch(self):
        p, line, r = self.ready()
        with patch("odoo.addons.gt_supplier_serial_list_intake.models.guard.physical",
                   return_value=([], {}, {})):
            with self.assertRaisesRegex(UserError, "differs"):
                p._action_done()
        self.assertFalse(line.lot_id)
        self.assertEqual(r.status, "verified")
        self.assertEqual(p.move_ids.purchase_line_id.qty_received, 0)
        self.assertFalse(self.env["stock.lot"].search([("product_id", "=", self.a.id), ("name", "=", "001")]))

    def test_native_transfers(self):
        p, line, review = self.ready()
        p.button_validate()
        original = review.completion
        warehouse = p.picking_type_id.warehouse_id
        stock = p.location_dest_id
        customer = self.env.ref("stock.stock_location_customers")
        shelf = self.env["stock.location"].create(dict(name="Shelf", location_id=stock.id))
        self.env["stock.quant"]._update_available_quantity(self.plain, stock, 2)
        for op, dest, product in [(warehouse.int_type_id, shelf, self.plain),
                                  (warehouse.out_type_id, customer, self.plain),
                                  (warehouse.out_type_id, p.location_id, self.a)]:
            vals = dict(product_id=product.id, product_uom_qty=1,
                        uom_id=product.uom_id.id, location_id=stock.id, location_dest_id=dest.id)
            if product == self.a:
                vals.update(origin_returned_move_id=p.move_ids.id, purchase_line_id=p.move_ids.purchase_line_id.id)
            transfer = self.env["stock.picking"].create(dict(
                picking_type_id=op.id, location_id=stock.id, location_dest_id=dest.id,
                move_ids=[Command.create(vals)]))
            transfer.action_confirm()
            transfer.action_assign()
            self.assertEqual(transfer.move_ids.quantity, 1)
            if product == self.a:
                transfer.move_line_ids.lot_id = line.lot_id
            transfer.move_ids.picked = True
            transfer.button_validate()
            self.assertEqual(transfer.state, "done")
            self.assertEqual(review.completion, original)
            self.assertEqual(review.status, "completed")

    def test_empty_master_and_wrong_product(self):
        self.submit("EMPTY")
        line = self.observe(self.pick.move_ids, ["EMPTY"])
        wrong = self.env["stock.lot"].create(dict(name="wrong", product_id=self.b.id))
        with self.assertRaises(UserError):
            line.lot_id = wrong
        line.lot_id = self.empty
        self.assertEqual(self.review(self.pick).status, "verified")
        self.pick.button_validate()
        self.assertEqual(line.lot_id, self.empty)

    def test_configured_purchase(self):
        operation = self.pick.picking_type_id
        operation.with_user(self.manager).gt_require_supplier_serial_verification = True
        p = receipt(self.env, self.vendor, [(self.a, 1), (self.plain, 1)])
        self.assertTrue(p._gt_protected())
        with self.assertRaises(UserError):
            p.button_validate()
        self.submit(pick=p)
        self.observe(p._gt_moves(), ["001"])
        (p.move_ids - p._gt_moves()).picked = True
        r = self.review(p)
        p.button_validate()
        self.assertEqual(r.status, "completed")
        self.assertEqual(sum(p.move_ids.purchase_line_id.mapped("qty_received")), 2)
        plain = receipt(self.env, self.vendor, [(self.plain, 1)])
        self.assertFalse(plain._gt_protected())
        plain.move_ids.picked = True
        plain.button_validate()
        self.assertEqual(plain.state, "done")

    def test_full_product_shortage(self):
        p = receipt(self.env, self.vendor, [(self.a, 1), (self.plain, 1)])
        self.submit(pick=p)
        p._gt_moves().move_line_ids.unlink()
        (p.move_ids - p._gt_moves()).picked = True
        r = self.review(p)
        self.assertEqual((r.physical, r.shortage), (0, 1))
        self.approve(r)
        p.with_context(skip_backorder=True).button_validate()
        self.assertEqual(r.status, "completed")
        self.assertEqual(p.backorder_ids.move_ids.product_id, self.a)
        self.assertTrue(p.backorder_ids.gt_required)

    def test_scale(self):
        for n in (100, 1000, 5000):
            p = receipt(self.env, self.vendor, [(self.a, n)])
            names = [f"scale-{n}-{i}" for i in range(n)]
            self.upload(csv_file([(SKU, name) for name in names]), p)
            self.observe(p.move_ids, names)
            self.env.flush_all()
            self.env.invalidate_all()
            self.assertEqual(self.review(p).matched, n)
