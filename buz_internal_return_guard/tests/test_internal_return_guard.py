from odoo import Command
from odoo.exceptions import UserError
from odoo.tests import TransactionCase


class TestInternalReturnGuard(TransactionCase):

    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        Location = cls.env['stock.location']
        cls.source = Location.create({'name': 'Return Guard Source', 'usage': 'internal'})
        cls.destination = Location.create({'name': 'Return Guard Destination', 'usage': 'internal'})
        cls.product = cls.env['product.product'].create({
            'name': 'Return Guard Product', 'type': 'product',
        })
        cls.picking_type = cls.env['stock.picking.type'].create({
            'name': 'Return Guard Internal',
            'code': 'internal',
            'sequence_code': 'RGI',
            'company_id': cls.env.company.id,
            'create_backorder': 'ask',
            'default_location_src_id': cls.source.id,
            'default_location_dest_id': cls.destination.id,
        })

    def _issue(self, demand, actual, extra=None):
        lines = [(self.product, demand, actual)] + (extra or [])
        picking = self.env['stock.picking'].create({
            'picking_type_id': self.picking_type.id,
            'location_id': self.source.id,
            'location_dest_id': self.destination.id,
            'move_ids_without_package': [Command.create({
                'name': product.name,
                'product_id': product.id,
                'product_uom': product.uom_id.id,
                'product_uom_qty': planned,
                'location_id': self.source.id,
                'location_dest_id': self.destination.id,
            }) for product, planned, _ in lines],
        })
        picking.action_confirm()
        for product, _, moved in lines:
            self.env['stock.quant']._update_available_quantity(product, self.source, moved)
        picking.action_assign()
        for move in picking.move_ids:
            move.quantity = next(moved for product, _, moved in lines if product == move.product_id)
        picking.with_context(skip_immediate=True, skip_backorder=True).button_validate()
        self.assertEqual(picking.state, 'done')
        return picking

    def _return(self, picking, qty, product=None):
        wizard = self.env['stock.return.picking'].with_context(
            active_id=picking.id, active_model='stock.picking',
        ).create({})
        wizard.product_return_moves.quantity = 0
        wizard.product_return_moves.filtered(
            lambda line: line.product_id == (product or self.product)
        ).quantity = qty
        return_id, _ = wizard._create_returns()
        return self.env['stock.picking'].browse(return_id)

    def _validate_return(self, picking, qty):
        picking.move_ids.quantity = qty
        picking.with_context(skip_immediate=True, skip_backorder=True).button_validate()

    def test_partial_issue_and_returns(self):
        picking = self._issue(10, 8)
        backorder = self.env['stock.picking'].search([('backorder_id', '=', picking.id)])
        self.assertTrue(backorder)
        self.assertEqual(picking.move_ids.quantity, 8)
        self.assertTrue(picking.internal_return_available)

        first_return = self._return(picking, 3)
        self._validate_return(first_return, 3)
        self.assertTrue(picking.internal_return_available)

        second_return = self._return(picking, 5)
        self._validate_return(second_return, 5)
        self.assertFalse(picking.internal_return_available)
        with self.assertRaises(UserError):
            self._return(picking, 1)

        self.env['stock.quant']._update_available_quantity(self.product, self.source, 2)
        backorder.action_assign()
        backorder.move_ids.quantity = 2
        backorder.with_context(skip_immediate=True, skip_backorder=True).button_validate()
        self.assertTrue(backorder.internal_return_available)
        self.assertFalse(picking.internal_return_available)

    def test_pending_return_cannot_validate_after_full_return(self):
        picking = self._issue(5, 5)
        first_return = self._return(picking, 3)
        pending_return = self._return(picking, 2)
        pending_return.move_ids.product_uom_qty = 3
        self._validate_return(first_return, 3)
        with self.assertRaises(UserError):
            self._validate_return(pending_return, 3)
        self.assertNotEqual(pending_return.state, 'done')

    def test_multiple_pending_returns_reserve_only_actual_issue(self):
        picking = self._issue(12, 10)
        self._return(picking, 5)
        second_return = self._return(picking, 4)
        wizard = self.env['stock.return.picking'].with_context(
            active_id=picking.id, active_model='stock.picking',
        ).create({})
        self.assertEqual(wizard.product_return_moves.quantity, 1)
        self._return(picking, 1)
        self.env.invalidate_all()
        self.assertFalse(picking.internal_return_available)
        with self.assertRaises(UserError):
            self._return(picking, 1)

        second_return.action_cancel()
        self.env.invalidate_all()
        self.assertTrue(picking.internal_return_available)
        self.assertEqual(picking._internal_return_limit(picking.move_ids, True), 4)

    def test_reverse_return_reopens_original(self):
        picking = self._issue(10, 10)
        first_return = self._return(picking, 10)
        self._validate_return(first_return, 10)
        self.env.invalidate_all()
        self.assertFalse(picking.internal_return_available)

        reversal = self._return(first_return, 4)
        self.env.invalidate_all()
        self.assertFalse(picking.internal_return_available)
        self._validate_return(reversal, 4)
        self.env.invalidate_all()
        self.assertTrue(picking.internal_return_available)
        self.assertEqual(picking._internal_return_limit(picking.move_ids, True), 4)

        second_return = self._return(picking, 4)
        self._validate_return(second_return, 4)
        self.env.invalidate_all()
        self.assertFalse(picking.internal_return_available)

    def test_third_level_pending_return_reserves_original(self):
        picking = self._issue(10, 10)
        first_return = self._return(picking, 10)
        self._validate_return(first_return, 10)
        reversal = self._return(first_return, 10)
        self._validate_return(reversal, 10)

        pending_return = self._return(reversal, 6)
        self.env.invalidate_all()
        self.assertEqual(picking._internal_return_limit(picking.move_ids, True), 4)
        with self.assertRaises(UserError):
            self._return(picking, 5)
        second_return = self._return(picking, 4)
        self._validate_return(second_return, 4)
        pending_return.move_ids.quantity = 7
        with self.assertRaises(UserError):
            self._validate_return(pending_return, 7)
        self._validate_return(pending_return, 6)
        self.env.invalidate_all()
        self.assertFalse(picking.internal_return_available)

    def test_partial_return_backorder_keeps_remainder_reserved(self):
        picking = self._issue(10, 10)
        first_return = self._return(picking, 7)
        self._validate_return(first_return, 5)
        backorder = self.env['stock.picking'].search([('backorder_id', '=', first_return.id)])
        self.assertTrue(backorder)
        self.assertEqual(picking._internal_return_limit(picking.move_ids, True), 3)
        backorder.action_cancel()
        self.assertEqual(picking._internal_return_limit(picking.move_ids, True), 5)

    def test_cannot_create_more_than_remaining(self):
        picking = self._issue(5, 5)
        first_return = self._return(picking, 3)
        self._validate_return(first_return, 3)
        with self.assertRaises(UserError):
            self._return(picking, 3)

    def test_cancelled_return_does_not_reduce_remaining(self):
        picking = self._issue(5, 5)
        cancelled_return = self._return(picking, 5)
        cancelled_return.action_cancel()
        self.assertTrue(picking.internal_return_available)
        full_return = self._return(picking, 5)
        self._validate_return(full_return, 5)
        self.assertFalse(picking.internal_return_available)

    def test_all_products_must_be_returned(self):
        other = self.env['product.product'].create({
            'name': 'Second Return Guard Product', 'type': 'product',
        })
        picking = self._issue(5, 5, extra=[(other, 2, 2)])
        first_return = self._return(picking, 5)
        self._validate_return(first_return, 5)
        self.assertTrue(picking.internal_return_available)
        second_return = self._return(picking, 2, product=other)
        for move in second_return.move_ids:
            move.quantity = 2
        second_return.with_context(skip_immediate=True, skip_backorder=True).button_validate()
        self.assertFalse(picking.internal_return_available)

    def test_receipt_return_is_unchanged(self):
        supplier = self.env.ref('stock.stock_location_suppliers')
        receipt_type = self.env['stock.picking.type'].create({
            'name': 'Return Guard Receipt',
            'code': 'incoming',
            'sequence_code': 'RGR',
            'company_id': self.env.company.id,
            'default_location_src_id': supplier.id,
            'default_location_dest_id': self.source.id,
        })
        receipt = self.env['stock.picking'].create({
            'picking_type_id': receipt_type.id,
            'location_id': supplier.id,
            'location_dest_id': self.source.id,
            'move_ids_without_package': [Command.create({
                'name': self.product.name,
                'product_id': self.product.id,
                'product_uom': self.product.uom_id.id,
                'product_uom_qty': 2,
                'location_id': supplier.id,
                'location_dest_id': self.source.id,
            })],
        })
        receipt.action_confirm()
        receipt.move_ids.quantity = 2
        receipt.with_context(skip_immediate=True, skip_backorder=True).button_validate()
        self.assertFalse(receipt.internal_return_available)
        self.assertTrue(self._return(receipt, 2))
