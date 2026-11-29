from datetime import datetime, time, timedelta

import psycopg2

from odoo import Command, fields
from odoo.exceptions import AccessError, UserError, ValidationError
from odoo.tests.common import TransactionCase, new_test_user, tagged
from odoo.tools import mute_logger

from odoo.addons.buz_valuation_lock.sql import PARAM


@tagged("post_install", "-at_install")
class TestValuationLock(TransactionCase):
    """History is built with no lock, aged by SQL, then the lock is set."""

    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        cls.env = cls.env(context=dict(
            cls.env.context, tracking_disable=True, no_reset_password=True,
            skip_partner_required_fields=True))
        today = fields.Date.context_today(cls.env.user)
        cls.lock = today.replace(day=1) - timedelta(days=1)
        cls.old = datetime.combine(cls.lock.replace(day=10), time(5, 0))
        cls.older = cls.old - timedelta(days=60)
        cls.env["ir.config_parameter"].set_param(PARAM, False)

        cls.company = cls.env.company
        cls.warehouse = cls.env["stock.warehouse"].search(
            [("company_id", "=", cls.company.id)], limit=1)
        cls.warehouse_2 = cls.env["stock.warehouse"].create(
            {"name": "VL second", "code": "VL2"})
        cls.stock = cls.warehouse.lot_stock_id
        cls.shelf = cls.env["stock.location"].create(
            {"name": "VL shelf", "usage": "internal", "location_id": cls.stock.id})
        cls.supplier = cls.env.ref("stock.stock_location_suppliers")
        cls.customer = cls.env.ref("stock.stock_location_customers")
        cls.category = cls.env["product.category"].create({
            "name": "VL FIFO", "property_cost_method": "fifo",
            "property_valuation": "manual_periodic"})
        cls.product = cls._new_product("VL goods")
        groups = ("base.group_user,stock.group_stock_manager,mrp.group_mrp_manager,"
                  "stock_picking_backdate_all.stock_picking_backdate_assign_group,"
                  "buz_mrp_backdate.group_mrp_backdate")
        cls.clerk = new_test_user(cls.env, "vl_clerk", groups=groups)
        cls.fixer = new_test_user(
            cls.env, "vl_fixer",
            groups=groups + ",buz_valuation_lock.group_lock_bypass")
        cls.manager = new_test_user(
            cls.env, "vl_manager",
            groups="base.group_user,buz_valuation_lock.group_lock_manager")

    # ------------------------------------------------------------ helpers
    @classmethod
    def _new_product(cls, name):
        return cls.env["product.product"].create({
            "name": name, "detailed_type": "product", "categ_id": cls.category.id})

    @classmethod
    def _transfer(cls, source, destination, qty, product=None, price=0.0,
                  validate=True, kind=None):
        product = product or cls.product
        kind = kind or ("incoming" if source == cls.supplier else
                        "outgoing" if destination == cls.customer else "internal")
        warehouse = (source if source.usage == "internal" else destination).warehouse_id
        picking_type = cls.env["stock.picking.type"].search(
            [("code", "=", kind), ("warehouse_id", "=", warehouse.id)], limit=1)
        picking = cls.env["stock.picking"].create({
            "picking_type_id": picking_type.id, "location_id": source.id,
            "location_dest_id": destination.id,
            "move_ids": [Command.create({
                "name": product.name, "product_id": product.id,
                "product_uom_qty": qty, "price_unit": price,
                "location_id": source.id, "location_dest_id": destination.id})]})
        picking.action_confirm()
        if validate:
            cls._validate(picking, qty)
        return picking

    @classmethod
    def _validate(cls, picking, qty):
        picking.move_ids.quantity = qty
        picking.move_ids.picked = True
        picking.with_context(
            skip_backorder=True, skip_sms=True,
            cancel_backorder=True).button_validate()
        assert picking.state == "done", picking.state

    @classmethod
    def _age(cls, moves, date):
        """Make done documents look as if they were entered on ``date``."""
        cls.env.flush_all()
        cr = cls.env.cr
        ids = tuple(moves.ids)
        cr.execute("UPDATE stock_move SET date=%s, create_date=%s WHERE id IN %s",
                   (date, date, ids))
        cr.execute("UPDATE stock_move_line SET date=%s, create_date=%s "
                   "WHERE move_id IN %s", (date, date, ids))
        cr.execute("UPDATE stock_picking SET date_done=%s, create_date=%s WHERE id IN "
                   "(SELECT picking_id FROM stock_move WHERE id IN %s)",
                   (date, date, ids))
        cr.execute("UPDATE stock_valuation_layer SET accounting_date=%s, create_date=%s "
                   "WHERE stock_move_id IN %s", (date, date, ids))
        cls.env.invalidate_all()

    def _old_receipt(self, qty=10, price=100, date=None, product=None):
        picking = self._transfer(
            self.supplier, self.stock, qty, price=price, product=product)
        self._age(picking.move_ids, date or self.old)
        return picking

    def _set_lock(self, day=None):
        self.env["ir.config_parameter"].set_param(
            PARAM, fields.Date.to_string(day or self.lock))

    def _layers(self, picking):
        return self.env["stock.valuation.layer"].search(
            [("stock_move_id", "in", picking.move_ids.ids)])

    def _snapshot(self, picking):
        self.env.invalidate_all()
        return (picking.date_done, picking.move_ids.mapped("date"),
                picking.move_line_ids.mapped("date"),
                self._layers(picking).mapped("accounting_date"))

    def _backdate(self, picking, date, user=None):
        return self.env["stock.picking.backdate.wiz"].with_user(
            user or self.clerk).create({
                "date": date, "picking_ids": [Command.set(picking.ids)],
            }).change_to_backdate()

    def _sql(self, query, params):
        self.env.flush_all()
        self.env.cr.execute(query, params)

    def _refused_sql(self, query, params):
        with self.assertRaises(psycopg2.Error) as caught, mute_logger("odoo.sql_db"):
            self._sql(query, params)
        self.assertIn("VALUATION_LOCK", str(caught.exception))

    # ------------------------------------------------------------ setting
    def test_the_lock_date_is_checked_restricted_and_logged(self):
        Param = self.env["ir.config_parameter"]
        for bad in ("2026-04-15", "30/04/2026", "2026-4-30", "abc"):
            with self.assertRaises(ValidationError):
                Param.set_param(PARAM, bad)
        with self.assertRaises(AccessError):
            Param.with_user(self.clerk).sudo().set_param(PARAM, "2026-04-30")
        with self.assertRaises(AccessError):
            self.env["buz.valuation.lock.wizard"].with_user(self.clerk).create(
                {"new_date": "2026-04-30"})
        Wizard = self.env["buz.valuation.lock.wizard"].with_user(self.manager)
        Log = self.env["buz.valuation.lock.log"]
        before = Log.search_count([])
        for day in ("2026-04-30", "2026-05-31", False):
            Wizard.create({"new_date": day}).action_apply()
        self.assertFalse(Param.get_param(PARAM))
        changes = Log.search([], limit=Log.search_count([]) - before)
        self.assertEqual(len(changes), 3)
        self.assertEqual(changes.user_id, self.manager)

    def test_without_a_lock_date_nothing_changes(self):
        picking = self._old_receipt()
        self._backdate(picking, self.older)
        self.assertEqual(picking.date_done, self.older)
        self.assertEqual(self._layers(picking).accounting_date, self.older)

    def test_the_day_is_counted_in_thai_time(self):
        self._set_lock()
        Lock = self.env["buz.valuation.lock"]
        last_second = datetime.combine(self.lock, time(16, 59, 59))
        self.assertTrue(Lock._is_locked(last_second))
        self.assertFalse(Lock._is_locked(last_second + timedelta(seconds=1)))
        self.env.cr.execute(
            "SELECT buz_vlock_day(%s) <= buz_vlock_date(),"
            " buz_vlock_day(%s) <= buz_vlock_date()",
            (str(last_second), str(last_second + timedelta(seconds=1))))
        self.assertEqual(self.env.cr.fetchone(), (True, False))

    # ------------------------------------------------------------ backdating
    def test_backdate_wizard_cannot_touch_the_locked_period(self):
        old = self._old_receipt()
        new = self._transfer(self.supplier, self.stock, 5, price=100)
        self._set_lock()
        recent = fields.Datetime.now() - timedelta(minutes=5)
        for picking, date in (
                (new, self.old),       # into the locked period
                (new, self.older),     # to long before it
                (old, recent),         # out of it
                (old, self.older),     # within it, to before the cut-off
                (old, self.old + timedelta(days=1))):
            before = self._snapshot(picking)
            with self.assertRaisesRegex(UserError, "ถูกล็อก"):
                self._backdate(picking, date)
            self.assertEqual(self._snapshot(picking), before)

    def test_backdate_within_the_open_period_still_works(self):
        picking = self._transfer(self.supplier, self.stock, 5, price=100)
        self._set_lock()
        start_of_open = datetime.combine(self.lock, time(17, 0))
        target = max(start_of_open, fields.Datetime.now() - timedelta(minutes=5))
        self._backdate(picking, target)
        self.assertEqual(picking.date_done, target)
        self.assertEqual(self._layers(picking).accounting_date, target)

    def test_a_transfer_inside_one_warehouse_is_locked_too(self):
        self._old_receipt()
        picking = self._transfer(self.stock, self.shelf, 2)
        self._age(picking.move_ids, self.old)
        self._set_lock()
        with self.assertRaises(UserError):
            self._backdate(picking, fields.Datetime.now())
        with self.assertRaises(UserError):
            picking.move_ids.write({"date": fields.Datetime.now()})
        with self.assertRaises(UserError):
            picking.move_line_ids.write({"quantity": 1})
        with self.assertRaises(UserError):
            picking.write({"date_done": fields.Datetime.now()})
        move, line = picking.move_ids.id, picking.move_line_ids.id
        self._refused_sql("UPDATE stock_move SET date=now() WHERE id=%s", (move,))
        self._refused_sql(
            "UPDATE stock_move_line SET quantity=1 WHERE id=%s", (line,))
        self._refused_sql(
            "UPDATE stock_picking SET date_done=now() WHERE id=%s", (picking.id,))
        self._refused_sql("DELETE FROM stock_move_line WHERE id=%s", (line,))

    def test_an_open_document_cannot_be_moved_in_by_sql(self):
        picking = self._transfer(self.supplier, self.stock, 5, price=100)
        self._set_lock()
        layer = self._layers(picking)
        self._refused_sql("UPDATE stock_move SET date=%s WHERE id=%s",
                          (self.old, picking.move_ids.id))
        self._refused_sql(
            "UPDATE stock_valuation_layer SET accounting_date=%s WHERE id=%s",
            (self.older, layer.id))

    # ------------------------------------------------------------ layers
    def test_locked_layers_are_frozen_but_their_queue_is_not(self):
        layer = self._layers(self._old_receipt())
        self._set_lock()
        for vals in ({"value": 1.0}, {"unit_cost": 1.0}, {"quantity": 1.0},
                     {"accounting_date": fields.Datetime.now()}):
            with self.assertRaises(UserError):
                layer.sudo().write(vals)
        with self.assertRaises(UserError):
            layer.sudo().unlink()
        for column in ("value", "unit_cost", "quantity", "accounting_date"):
            new = "now()" if column == "accounting_date" else "1"
            self._refused_sql(
                "UPDATE stock_valuation_layer SET %s=%s WHERE id=%%s" % (column, new),
                (layer.id,))
        self._refused_sql(
            "DELETE FROM stock_valuation_layer WHERE id=%s", (layer.id,))
        layer.sudo().write({"remaining_qty": 9.0, "remaining_value": 900.0})
        self.env.flush_all()
        self.assertEqual(layer.remaining_qty, 9.0)

    def test_no_layer_can_be_created_in_the_locked_period(self):
        picking = self._old_receipt()
        self._set_lock()
        values = {"product_id": self.product.id, "company_id": self.company.id,
                  "quantity": 1.0, "value": 1.0, "unit_cost": 1.0}
        Layer = self.env["stock.valuation.layer"].sudo()
        for extra in ({"accounting_date": self.old},
                      {"stock_move_id": picking.move_ids.id},
                      # value only, but not the correction of an issue
                      {"quantity": 0.0, "stock_move_id": picking.move_ids.id,
                       "stock_valuation_layer_id": self._layers(picking).id}):
            with self.assertRaises(UserError):
                Layer.create(dict(values, **extra))
        self._refused_sql(
            "INSERT INTO stock_valuation_layer (product_id, company_id, quantity,"
            " value, accounting_date, create_date) VALUES (%s, %s, 1, 1, %s, now())",
            (self.product.id, self.company.id, self.old))
        self.assertTrue(Layer.create(values))

    def test_a_vendor_bill_difference_is_booked_in_the_month_of_the_bill(self):
        picking = self._old_receipt()
        parent = self._layers(picking)
        journal = self.env["account.journal"].search(
            [("type", "=", "purchase"), ("company_id", "=", self.company.id)], limit=1)
        partner = self.env["res.partner"].create({"name": "VL vendor"})

        def bill_line(date):
            return self.env["account.move"].create({
                "move_type": "in_invoice", "partner_id": partner.id,
                "journal_id": journal.id, "invoice_date": date, "date": date,
                "invoice_line_ids": [Command.create({
                    "name": "x", "quantity": 1, "price_unit": 5,
                    "tax_ids": [Command.clear()]})],
            }).invoice_line_ids

        self._set_lock()
        today = fields.Date.context_today(self.env.user)

        def difference(line):
            return self.env["stock.valuation.layer"].sudo().create({
                "product_id": self.product.id, "company_id": self.company.id,
                "quantity": 0.0, "value": 5.0, "unit_cost": 0.0,
                "stock_move_id": picking.move_ids.id,
                "stock_valuation_layer_id": parent.id,
                "account_move_line_id": line.id})

        line = bill_line(today)
        layer = difference(line)
        self.assertEqual(layer.accounting_date.date(), line.date)
        old_line = bill_line(self.lock.replace(day=10))
        if old_line.date <= self.lock:
            with self.assertRaises(UserError):
                difference(old_line)

    # ------------------------------------------------------------ daily work
    def test_todays_work_on_old_stock_is_not_blocked(self):
        receipt = self._old_receipt(qty=10, price=100)
        delivery_old = self._transfer(self.stock, self.customer, 2)
        self._age(delivery_old.move_ids, self.old + timedelta(hours=1))
        planned = self._transfer(self.supplier, self.stock, 3, price=100,
                                 validate=False)
        planned.write({"scheduled_date": self.old})
        self._set_lock()

        self._validate(planned, 3)
        self._transfer(self.supplier, self.stock, 4, price=120)
        self._transfer(self.stock, self.customer, 3)
        self._transfer(self.stock, self.warehouse_2.lot_stock_id, 2)
        back = self.env["stock.return.picking"].with_context(
            active_id=delivery_old.id, active_model="stock.picking",
            active_ids=delivery_old.ids).create({})
        back.product_return_moves.quantity = 1
        returned = self.env["stock.picking"].browse(
            back.create_returns()["res_id"])
        self._validate(returned, 1)
        self.env.flush_all()
        self.assertLess(self._layers(receipt).remaining_qty, 8)

    def test_receiving_goods_corrects_an_old_negative_issue(self):
        product = self._new_product("VL negative")
        self._old_receipt(qty=4, price=50, product=product,
                          date=self.old - timedelta(days=1))
        issue = self._transfer(self.stock, self.customer, 4, product=product)
        self._age(issue.move_ids, self.old)
        # shipped before it was received: the issue waits at an estimated cost
        # (stock can no longer be driven negative through the screens here)
        self._sql("UPDATE stock_valuation_layer SET remaining_qty=-4, unit_cost=30,"
                  " value=-120 WHERE stock_move_id=%s", (issue.move_ids.id,))
        self.env.invalidate_all()
        self._set_lock()
        self._transfer(self.supplier, self.stock, 10, price=80, product=product)
        self.env.flush_all()
        correction = self._layers(issue).filtered(lambda l: not l.quantity)
        self.assertTrue(correction, "Odoo adds a value row to the old issue")
        self.assertEqual(correction.accounting_date, self.old)
        self.assertEqual(correction.value, -80.0)

    def test_done_quantities_of_the_locked_period_cannot_be_edited(self):
        old = self._old_receipt()
        self._set_lock()
        with self.assertRaisesRegex(UserError, "ถูกล็อก"):
            old.move_line_ids.write({"quantity": 12})
        self._refused_sql("UPDATE stock_move SET quantity=12 WHERE id=%s",
                          (old.move_ids.id,))

    # ------------------------------------------------------------ landed cost
    def test_landed_cost_dated_in_the_locked_period_is_refused(self):
        picking = self._old_receipt()
        fee = self.env["product.product"].create({
            "name": "VL freight", "detailed_type": "service",
            "landed_cost_ok": True})
        account = self.env["account.account"].search(
            [("company_id", "=", self.company.id),
             ("account_type", "=", "expense")], limit=1)

        def cost(date):
            record = self.env["stock.landed.cost"].create({
                "date": date, "picking_ids": [Command.set(picking.ids)],
                "cost_lines": [Command.create({
                    "product_id": fee.id, "name": "freight", "price_unit": 50,
                    "split_method": "equal", "account_id": account.id})]})
            record.compute_landed_cost()
            return record

        self._set_lock()
        refused = cost(self.lock.replace(day=10))
        with self.assertRaisesRegex(UserError, "ถูกล็อก"):
            refused.button_validate()
        today = cost(fields.Date.context_today(self.env.user))
        today.button_validate()
        self.assertEqual(today.state, "done")
        with self.assertRaises(UserError):
            today.write({"date": self.lock.replace(day=10)})
        self._refused_sql(
            "UPDATE stock_landed_cost SET date=%s WHERE id=%s",
            (self.lock, today.id))

    # ------------------------------------------------------------ manufacturing
    def _order(self, finished, component):
        bom = self.env["mrp.bom"].create({
            "product_tmpl_id": finished.product_tmpl_id.id, "product_qty": 1,
            "bom_line_ids": [Command.create(
                {"product_id": component.id, "product_qty": 1})]})
        order = self.env["mrp.production"].create(
            {"product_id": finished.id, "bom_id": bom.id, "product_qty": 1})
        order.action_confirm()
        return order

    def _produce(self, order):
        order.qty_producing = 1
        order._set_qty_producing()
        order.move_raw_ids.picked = True
        order.with_context(
            skip_backorder=True, skip_consumption=True,
            skip_immediate=True).button_mark_done()
        self.assertEqual(order.state, "done")

    def test_manufacturing_today_works_and_cannot_be_moved_in(self):
        finished = self._new_product("VL finished")
        self._old_receipt()
        old_order = self._order(finished, self.product)
        self._produce(old_order)
        self._age(old_order.move_raw_ids | old_order.move_finished_ids, self.old)
        self._sql("UPDATE mrp_production SET date_finished=%s, create_date=%s "
                  "WHERE id=%s", (self.old, self.old, old_order.id))
        self.env.invalidate_all()
        planned = self._order(finished, self.product)
        planned.write({"date_start": self.old})
        self._set_lock()

        self._produce(planned)
        for order, date in ((planned, self.old), (old_order, fields.Datetime.now())):
            wizard = self.env["mrp.backdate.wizard"].with_user(self.clerk).create({
                "production_id": order.id, "backdate": date,
                "backdate_remark": "test"})
            before = order.move_raw_ids.mapped("date")
            with self.assertRaisesRegex(UserError, "ถูกล็อก"):
                wizard.action_apply_backdate()
            self.env.invalidate_all()
            self.assertEqual(order.move_raw_ids.mapped("date"), before)
        self._refused_sql(
            "UPDATE mrp_production SET date_finished=now() WHERE id=%s",
            (old_order.id,))

    def test_count_partial_receipt_and_unbuild_today_still_work(self):
        finished = self._new_product("VL unbuild")
        self._old_receipt()
        order = self._order(finished, self.product)
        self._produce(order)
        self._age(order.move_raw_ids | order.move_finished_ids, self.old)
        self._sql("UPDATE mrp_production SET date_finished=%s, create_date=%s "
                  "WHERE id=%s", (self.old, self.old, order.id))
        planned = self._transfer(self.supplier, self.stock, 6, price=100,
                                 validate=False)
        planned.write({"scheduled_date": self.old})
        self.env.invalidate_all()
        self._set_lock()

        # part of a receipt planned in the locked month, the rest backordered
        planned.move_ids.quantity = 2
        planned.move_ids.picked = True
        planned.with_context(skip_backorder=True, skip_sms=True).button_validate()
        self.assertEqual(planned.state, "done")
        # inventory count
        quant = self.env["stock.quant"].with_context(inventory_mode=True).create({
            "product_id": self.product.id, "location_id": self.shelf.id,
            "inventory_quantity": 3})
        quant.action_apply_inventory()
        # taking apart an order of the locked month
        unbuild = self.env["mrp.unbuild"].create(
            {"mo_id": order.id, "product_id": finished.id, "product_qty": 1,
             "product_uom_id": finished.uom_id.id,
             "location_id": order.location_dest_id.id,
             "location_dest_id": order.location_src_id.id})
        # the screen button on DEV and production (buz_unbuild_state_guard)
        getattr(unbuild, "action_direct_unbuild", unbuild.action_unbuild)()
        self.env.flush_all()
        self.assertEqual(unbuild.state, "done")
        wizard = self.env["mrp.backdate.wizard"].with_user(self.clerk).create({
            "unbuild_id": unbuild.id, "backdate": self.old,
            "backdate_remark": "test"})
        with self.assertRaisesRegex(UserError, "ถูกล็อก"):
            wizard.action_apply_backdate()

    # ------------------------------------------------------------ passing it
    def test_the_bypass_group_may_repair_and_is_recorded(self):
        picking = self._old_receipt()
        self._set_lock()
        Log = self.env["buz.valuation.lock.log"]
        before = Log.search_count([("action", "=", "bypass")])
        target = self.old + timedelta(days=1)
        self._backdate(picking, target, user=self.fixer)
        self.env.flush_all()
        self.assertEqual(picking.date_done, target)
        self.assertEqual(self._layers(picking).accounting_date, target)
        self.assertGreater(Log.search_count([("action", "=", "bypass")]), before)

    def test_a_script_may_open_the_lock_for_its_transaction(self):
        layer = self._layers(self._old_receipt())
        self._set_lock()
        with self.env.cr.savepoint():
            self._sql("SET LOCAL buz.valuation_lock_bypass = 'on'", ())
            self._sql("UPDATE stock_valuation_layer SET value=1 WHERE id=%s",
                      (layer.id,))
            self._sql("SET LOCAL buz.valuation_lock_bypass = 'off'", ())
        self._refused_sql(
            "UPDATE stock_valuation_layer SET value=2 WHERE id=%s", (layer.id,))

    def test_moving_the_lock_back_reopens_the_month(self):
        layer = self._layers(self._old_receipt())
        self._set_lock()
        with self.assertRaises(UserError):
            layer.sudo().write({"value": 1.0})
        self._set_lock(self.lock.replace(day=1) - timedelta(days=1))
        layer.sudo().write({"value": 1.0})
        self.env.flush_all()
