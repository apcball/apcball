# -*- coding: utf-8 -*-
"""
An inter-warehouse transfer must be value-neutral (in leg == out leg) in the two cases
the origin split does not cover:

A. Source short: nothing was consumed from the source FIFO queue, so there are no
   consumed origin splits. The destination layer kept the value stock_by_locations
   booked: abs(source location cost history). Prod: EMTN26120009 in 28.82 vs out 674.40
   (FG10 history -14.4102).
B. Zero-cost origin: the consumed origin layer is worth 0, so the out leg is 0. The
   split treated out value 0 as "unknown" and fell back to the booked value.
   Prod: FG10/INT/26/12/00034 in 18.59 vs out 0.
"""

from odoo.tests.common import TransactionCase, tagged


@tagged('post_install', '-at_install')
class TestTransferInEqualsOut(TransactionCase):

    def setUp(self):
        super().setUp()
        self.layer_model = self.env['stock.valuation.layer']
        company = self.env.company
        categ = self.env['product.category'].create({
            'name': 'In Equals Out',
            'property_cost_method': 'fifo',
            'property_valuation': 'manual_periodic',
        })
        self.product = self.env['product.product'].create({
            'name': 'In Equals Out Product', 'type': 'product',
            'categ_id': categ.id, 'standard_price': 100.0,
        })
        self.wh1 = self.env['stock.warehouse'].search(
            [('company_id', '=', company.id)], limit=1)
        self.wh2 = self.env['stock.warehouse'].search(
            [('company_id', '=', company.id), ('id', '!=', self.wh1.id)], limit=1)
        if not self.wh2:
            self.wh2 = self.env['stock.warehouse'].create(
                {'name': 'In Equals Out WH2', 'code': 'IEO2', 'company_id': company.id})
        self.supplier = self.env.ref('stock.stock_location_suppliers')
        params = self.env['ir.config_parameter'].sudo()
        params.set_param('stock_fifo_by_location.negative_balance_mode', 'warning')
        params.set_param('stock_fifo_by_location.shortage_policy', 'fallback')
        params.set_param('stock_fifo_by_location.empty_queue_fallback_mode', 'warning')

    def _receipt(self, qty, price):
        picking = self.env['stock.picking'].create({
            'picking_type_id': self.wh1.in_type_id.id,
            'location_id': self.supplier.id,
            'location_dest_id': self.wh1.lot_stock_id.id,
        })
        self.env['stock.move'].create({
            'name': 'receipt', 'product_id': self.product.id,
            'product_uom_qty': qty, 'product_uom': self.product.uom_id.id,
            'picking_id': picking.id, 'location_id': self.supplier.id,
            'location_dest_id': self.wh1.lot_stock_id.id, 'price_unit': price,
        })
        picking.action_confirm()
        picking.action_assign()
        for ml in picking.move_line_ids:
            ml.quantity = ml.move_id.product_uom_qty
        picking.button_validate()
        return picking

    def _transfer(self, qty):
        picking = self.env['stock.picking'].create({
            'picking_type_id': self.wh1.int_type_id.id,
            'location_id': self.wh1.lot_stock_id.id,
            'location_dest_id': self.wh2.lot_stock_id.id,
        })
        move = self.env['stock.move'].create({
            'name': 'transfer', 'product_id': self.product.id,
            'product_uom_qty': qty, 'product_uom': self.product.uom_id.id,
            'picking_id': picking.id, 'location_id': self.wh1.lot_stock_id.id,
            'location_dest_id': self.wh2.lot_stock_id.id,
        })
        picking.action_confirm()
        picking.action_assign()
        move.quantity = qty
        move.picked = True
        picking.with_context(skip_warehouse_consistency_check=True).button_validate()
        self.assertEqual(picking.state, 'done')
        return picking

    def _legs(self, picking):
        layers = self.layer_model.search([('stock_move_id', 'in', picking.move_ids.ids)])
        in_layers = layers.filtered(lambda l: l.quantity > 0)
        out_layers = layers.filtered(lambda l: l.quantity < 0)
        self.assertTrue(in_layers and out_layers, 'transfer must book both legs')
        return in_layers, out_layers

    def _negative_source_history(self, price):
        """The source location's average gone negative, as on prod FG10/PD01."""
        self.env['product.cost.location.history'].create({
            'company_id': self.env.company.id,
            'currency_id': self.env.company.currency_id.id,
            'location_id': self.wh1.lot_stock_id.id,
            'product_id': self.product.id,
            'standard_price': price,
            'qty': -117.0,
            'date': '2000-01-01 00:00:00',
        })

    def test_short_source_transfer_in_equals_out(self):
        self._negative_source_history(-14.4102)
        # stock on hand but no FIFO layer behind it: the source queue is short
        self.env['stock.quant']._update_available_quantity(
            self.product, self.wh1.lot_stock_id, 2.0)
        picking = self._transfer(2.0)
        out_layers = self._legs(picking)[1]
        self.assertLess(sum(out_layers.mapped('remaining_qty')), 0.0, 'source must be short')
        in_layers, out_layers = self._legs(picking)
        out_value = -sum(out_layers.mapped('value'))
        self.assertGreater(out_value, 0.0)
        self.assertAlmostEqual(sum(in_layers.mapped('value')), out_value, places=2)
        self.assertAlmostEqual(sum(in_layers.mapped('remaining_value')), out_value, places=2)

    def test_zero_cost_origin_transfer_stays_zero(self):
        receipt = self._receipt(10.0, 0.0)  # free goods: origin layer worth 0
        # pin it at 0 whatever price the receipt hooks booked
        base = self.layer_model.search([
            ('stock_move_id', '=', receipt.move_ids.id), ('quantity', '>', 0)])
        base.write({'value': 0.0, 'unit_cost': 0.0, 'remaining_value': 0.0,
                    'origin_remaining_value': 0.0})
        self.product.standard_price = 100.0  # what the in layer would be booked at
        picking = self._transfer(1.0)
        in_layers, out_layers = self._legs(picking)
        self.assertAlmostEqual(sum(out_layers.mapped('value')), 0.0, places=2)
        self.assertAlmostEqual(sum(in_layers.mapped('value')), 0.0, places=2)

    def test_allocate_split_values_zero_out_value_is_a_cost(self):
        move = self.env['stock.move']
        rounding = self.product.uom_id.rounding
        origin = self.layer_model
        values, rest = move._allocate_split_values(
            [(origin, 1.0, 0.0)], 0.0, 1.0, 0.0, 18.59, rounding)
        self.assertEqual(values, [0.0])
        self.assertEqual(rest, 0.0)
        # no out leg at all (None): still spread the fallback total
        values, rest = move._allocate_split_values(
            [(origin, 1.0, 0.0)], 0.0, 1.0, None, 18.59, rounding)
        self.assertAlmostEqual(values[0], 18.59)
