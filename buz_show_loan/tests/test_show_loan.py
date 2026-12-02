from odoo import Command, fields
from odoo.exceptions import AccessError, UserError, ValidationError
from odoo.tests import Form, TransactionCase


class TestShowLoan(TransactionCase):

    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        Location = cls.env['stock.location']
        fg10 = Location.create({'name': 'FG10', 'usage': 'view'})
        fg40 = Location.create({'name': 'FG40', 'usage': 'view'})
        cls.source = Location.create({'name': 'Stock', 'usage': 'internal',
                                      'location_id': fg10.id})
        cls.return_dest = Location.create({'name': 'Stock', 'usage': 'internal',
                                           'location_id': fg40.id})
        cls.loan_dest = Location.create({'name': 'Showroom', 'usage': 'internal'})
        cls.partner = cls.env['res.partner'].create({'name': 'Show Borrower'})
        cls.product = cls.env['product.product'].create({'name': 'Show Product', 'type': 'product'})
        PickingType = cls.env['stock.picking.type']
        cls.bg_types = {}
        for code in ('BG-PJ', 'BG-RT', 'BG-OL'):
            sequence = cls.env['ir.sequence'].create({'name': code, 'code': code, 'prefix': code + '-'})
            cls.bg_types[code] = PickingType.create({
                'name': code, 'code': 'internal', 'sequence_code': code,
                'sequence_id': sequence.id, 'company_id': cls.env.company.id,
                'create_backorder': 'always',
                'default_location_src_id': cls.source.id,
                'default_location_dest_id': cls.loan_dest.id,
            })
        sequence = cls.env['ir.sequence'].create({'name': 'RBG', 'code': 'RBG', 'prefix': 'RBG/'})
        cls.rbg_type = PickingType.create({
            'name': 'RBG', 'code': 'internal', 'sequence_code': 'RBG',
            'sequence_id': sequence.id, 'company_id': cls.env.company.id,
            'default_location_src_id': cls.loan_dest.id,
            'default_location_dest_id': cls.return_dest.id,
        })

    def _loan(self, code='BG-PJ', qty=5, **values):
        vals = {
            'partner_id': self.partner.id,
            'picking_type_id': self.bg_types[code].id,
            'location_dest_id': self.loan_dest.id,
            'line_ids': [Command.create({
                'product_id': self.product.id,
                'uom_id': self.product.uom_id.id,
                'qty_requested': qty,
            })],
        }
        vals.update(values)
        return self.env['buz.show.loan'].create(vals)

    def _done(self, picking, qty):
        self.env['stock.quant']._update_available_quantity(self.product, picking.location_id, qty)
        picking.action_assign()
        picking.move_ids.write({'quantity': qty})
        picking.with_context(skip_immediate=True, skip_backorder=True).button_validate()
        self.assertEqual(picking.state, 'done')

    def _return(self, loan, qty):
        wizard = self.env['buz.show.loan.return.wizard'].with_context(
            default_loan_id=loan.id,
        ).create({'picking_type_id': self.rbg_type.id})
        wizard.line_ids.qty_return = qty
        action = wizard.action_confirm()
        return self.env['stock.picking'].browse(action['res_id'])

    def test_operation_type_updates_editable_destination(self):
        loan = self.env['buz.show.loan'].new({
            'picking_type_id': self.bg_types['BG-PJ'].id,
        })
        loan._onchange_picking_type_id()
        self.assertEqual(loan.location_dest_id, self.loan_dest)

        loan.location_dest_id = self.source
        self.assertEqual(loan.location_dest_id, self.source)

        self.bg_types['BG-RT'].default_location_dest_id = self.return_dest
        loan.picking_type_id = self.bg_types['BG-RT']
        loan._onchange_picking_type_id()
        self.assertEqual(loan.location_dest_id, self.return_dest)

        self.bg_types['BG-OL'].default_location_dest_id = False
        loan.picking_type_id = self.bg_types['BG-OL']
        loan._onchange_picking_type_id()
        self.assertFalse(loan.location_dest_id)

    def test_bg_types_and_confirm_once(self):
        for code in ('BG-PJ', 'BG-RT', 'BG-OL'):
            loan = self._loan(code)
            loan.action_confirm()
            self.assertEqual(loan.picking_id.location_id, self.source)
            self.assertEqual(loan.picking_id.location_dest_id, self.loan_dest)
            self.assertTrue(loan.name.startswith(code))
            self.assertEqual(loan.picking_id.show_loan_id, loan)
            with self.assertRaises(UserError):
                loan.action_confirm()
            with self.assertRaises(UserError):
                self.env['buz.show.loan.line'].create({
                    'loan_id': loan.id,
                    'product_id': self.product.id,
                    'uom_id': self.product.uom_id.id,
                    'qty_requested': 1,
                })

    def test_bg_route_cannot_change_on_transfer_or_operation(self):
        loan = self._loan()
        loan.action_confirm()
        picking = loan.picking_id
        move = picking.move_ids
        for record, values in (
                (picking, {'location_id': self.return_dest.id}),
                (picking, {'location_dest_id': self.return_dest.id}),
                (move, {'location_id': self.return_dest.id}),
                (move, {'location_dest_id': self.return_dest.id}),
                (picking, {'show_loan_role': False})):
            with self.assertRaises(ValidationError), self.env.cr.savepoint():
                record.write(values)
        self.assertEqual(picking.location_id, self.source)
        self.assertEqual(picking.location_dest_id, self.loan_dest)
        self.assertEqual(move.location_id, self.source)
        self.assertEqual(move.location_dest_id, self.loan_dest)

    def test_unlinked_transfer_route_remains_editable(self):
        picking = self.env['stock.picking'].create({
            'picking_type_id': self.bg_types['BG-PJ'].id,
            'location_id': self.source.id,
            'location_dest_id': self.loan_dest.id,
        })
        picking.location_dest_id = self.return_dest
        self.assertEqual(picking.location_dest_id, self.return_dest)

    def test_bg_detailed_locations_stay_within_loan_route(self):
        source_bin = self.env['stock.location'].create({
            'name': 'Bin', 'usage': 'internal', 'location_id': self.source.id,
        })
        dest_bin = self.env['stock.location'].create({
            'name': 'Bin', 'usage': 'internal', 'location_id': self.loan_dest.id,
        })
        loan = self._loan()
        loan.action_confirm()
        picking = loan.picking_id
        move = picking.move_ids
        line = self.env['stock.move.line'].create({
            'picking_id': picking.id, 'move_id': move.id,
            'product_id': self.product.id, 'product_uom_id': self.product.uom_id.id,
            'location_id': source_bin.id, 'location_dest_id': dest_bin.id,
        })
        for values in ({'location_id': self.return_dest.id},
                       {'location_dest_id': self.return_dest.id}):
            with self.assertRaises(ValidationError), self.env.cr.savepoint():
                line.write(values)
        self.assertEqual(line.location_id, source_bin)
        self.assertEqual(line.location_dest_id, dest_bin)

    def test_bg_done_detail_location_cannot_change(self):
        loan = self._loan()
        loan.action_confirm()
        self._done(loan.picking_id, 5)
        line = loan.picking_id.move_line_ids[:1]
        dest_bin = self.env['stock.location'].create({
            'name': 'Bin', 'usage': 'internal', 'location_id': self.loan_dest.id,
        })
        with self.assertRaises(ValidationError), self.env.cr.savepoint():
            line.write({'location_dest_id': dest_bin.id})

    def test_bg_validate_rejects_preexisting_route_mismatch(self):
        loan = self._loan()
        loan.action_confirm()
        picking = loan.picking_id
        self.env['stock.quant']._update_available_quantity(self.product, self.source, 5)
        picking.action_assign()
        picking.move_ids.write({'quantity': 5})
        # จำลองข้อมูลเก่าที่ถูกแก้นอก ORM เพื่อทดสอบด่านก่อนลงสต็อก
        self.env.cr.execute('UPDATE stock_picking SET location_dest_id = %s WHERE id = %s',
                            [self.return_dest.id, picking.id])
        picking.invalidate_recordset(['location_dest_id'])
        with self.assertRaises(ValidationError), self.env.cr.savepoint():
            picking.with_context(skip_immediate=True, skip_backorder=True).button_validate()
        self.assertNotEqual(picking.state, 'done')

    def test_partial_returns_link_and_balance(self):
        loan = self._loan()
        loan.action_confirm()
        with self.assertRaises(UserError):
            loan.action_create_return()
        self._done(loan.picking_id, 5)
        first = self._return(loan, 2)
        self.assertEqual(first.origin, loan.picking_id.name)
        self.assertEqual(first.show_loan_id, loan)
        self.assertEqual(first.location_id, self.loan_dest)
        self.assertEqual(first.location_dest_id, self.return_dest)
        self.assertEqual(loan.line_ids.qty_available, 3)
        with self.assertRaises(ValidationError):
            self._return(loan, 4)
        self._done(first, 2)
        second = self._return(loan, 3)
        self._done(second, 3)
        self.assertEqual(loan.line_ids.qty_returned, 5)
        self.assertEqual(loan.line_ids.qty_available, 0)

    def test_create_return_form_preserves_loan_line(self):
        loan = self._loan()
        loan.action_confirm()
        self._done(loan.picking_id, 5)
        form = Form(self.env['buz.show.loan.return.wizard'].with_context(
            default_loan_id=loan.id,
        ))
        with form.line_ids.edit(0) as row:
            row.qty_return = 2
        wizard = form.save()
        self.assertEqual(wizard.line_ids.loan_line_id, loan.line_ids)
        action = wizard.action_confirm()
        returned = self.env['stock.picking'].browse(action['res_id'])
        self.assertEqual(returned.move_ids.show_loan_line_id, loan.line_ids)
        self.assertEqual(returned.move_ids.product_uom_qty, 2)

    def test_cancelled_return_releases_balance(self):
        loan = self._loan()
        loan.action_confirm()
        self._done(loan.picking_id, 5)
        returned = self._return(loan, 3)
        self.assertEqual(loan.line_ids.qty_available, 2)
        returned.action_cancel()
        self.assertEqual(loan.line_ids.qty_available, 5)

    def test_validate_rejects_edited_over_return(self):
        loan = self._loan()
        loan.action_confirm()
        self._done(loan.picking_id, 5)
        returned = self._return(loan, 2)
        self.env['stock.quant']._update_available_quantity(self.product, self.loan_dest, 6)
        returned.action_assign()
        returned.move_ids.write({'quantity': 6})
        with self.assertRaises(ValidationError):
            returned.with_context(skip_immediate=True, skip_backorder=True).button_validate()

    def test_bg_backorder_keeps_loan_link(self):
        loan = self._loan()
        loan.action_confirm()
        self.env['stock.quant']._update_available_quantity(self.product, self.source, 5)
        picking = loan.picking_id
        picking.action_assign()
        picking.move_ids.write({'quantity': 2})
        picking.with_context(skip_immediate=True).button_validate()
        backorder = self.env['stock.picking'].search([('backorder_id', '=', picking.id)])
        self.assertEqual(len(backorder), 1)
        self.assertEqual(backorder.show_loan_id, loan)
        self.assertEqual(backorder.show_loan_role, 'loan')
        self.assertEqual(backorder.move_ids.show_loan_line_id, loan.line_ids)
        self.assertEqual(loan.line_ids.qty_issued, 2)
        self._done(backorder, 3)
        self.assertEqual(loan.line_ids.qty_issued, 5)

    def test_menu_follows_transfers(self):
        menu = self.env.ref('buz_show_loan.menu_show_loan')
        self.assertEqual(menu.parent_id, self.env.ref('stock.menu_stock_warehouse_mgmt'))
        self.assertEqual(menu.sequence, 2)
        self.assertEqual(self.env.ref('stock.menu_stock_adjustments').sequence, 3)

    def test_transfer_header_fields(self):
        tag = self.env['buz.picking.tag'].create({'name': 'Show loan'})
        scheduled = fields.Datetime.to_datetime('2026-11-26 08:30:00')
        loan = self._loan(
            requisition_order='REQ-001', scheduled_date=scheduled,
            origin='REQUEST-001', tag_ids=[Command.set(tag.ids)],
            analytic_auto_sync=False,
        )
        self.assertEqual(loan.location_id, self.source)
        loan.action_confirm()
        picking = loan.picking_id
        self.assertEqual(picking.partner_id, loan.partner_id)
        self.assertEqual(picking.picking_type_id, loan.picking_type_id)
        self.assertEqual(picking.scheduled_date, scheduled)
        self.assertEqual(picking.origin, 'REQUEST-001')
        self.assertEqual(picking.tag_ids, tag)
        if 'requisition_order' in picking._fields:
            self.assertEqual(picking.requisition_order, 'REQ-001')
        if 'analytic_auto_sync' in picking._fields:
            self.assertFalse(picking.analytic_auto_sync)

    def test_operation_description_and_actual_quantity(self):
        loan = self._loan(qty=5)
        loan.line_ids.description = 'Showroom display unit'
        self.assertEqual(loan.line_ids.qty_issued, 0)
        loan.action_confirm()
        move = loan.picking_id.move_ids_without_package
        self.assertEqual(move.name, 'Showroom display unit')
        self.assertEqual(move.description_picking, 'Showroom display unit')
        self.assertEqual(move.product_uom_qty, 5)
        self._done(loan.picking_id, 5)
        self.assertEqual(loan.line_ids.qty_issued, 5)

    def test_analytic_distribution_needs_transfer_field(self):
        if 'analytic_distribution' in self.env['stock.move']._fields:
            self.skipTest('Stock analytic support is installed in this database.')
        loan = self._loan()
        loan.line_ids.analytic_distribution = {'1': 100}
        with self.assertRaises(ValidationError):
            loan.action_confirm()
        self.assertFalse(loan.picking_id)

    def test_additional_info_flows_to_and_from_bg(self):
        carrier_product = self.env['product.product'].create({
            'name': 'Show Loan Shipping', 'type': 'service',
        })
        carrier = self.env['delivery.carrier'].create({
            'name': 'Show Loan Carrier', 'delivery_type': 'fixed',
            'product_id': carrier_product.id, 'fixed_price': 0,
        })
        responsible = self.env['res.users'].create({
            'name': 'Show Loan Responsible', 'login': 'show_loan_responsible',
            'groups_id': [Command.link(self.env.ref('stock.group_stock_user').id)],
        })
        department = self.env['hr.department'].create({'name': 'Showroom'})
        employee = self.env['hr.employee'].create({
            'name': 'Show Loan Employee', 'user_id': responsible.id,
            'department_id': department.id,
        })
        loan = self._loan(carrier_id=carrier.id, move_type='one', user_id=responsible.id)
        self.assertEqual(loan.employee_id, employee)
        self.assertEqual(loan.department_id, department)
        loan.action_confirm()
        picking = loan.picking_id
        self.assertEqual(picking.carrier_id, carrier)
        self.assertEqual(picking.move_type, 'one')
        self.assertEqual(picking.user_id, responsible)
        picking.carrier_tracking_ref = 'TRACK-001'
        self.assertEqual(loan.carrier_tracking_ref, 'TRACK-001')
        group = self.env['procurement.group'].create({'name': 'Show Loan Group'})
        picking.move_ids.group_id = group
        self.assertEqual(loan.group_id, group)
        batch = self.env['stock.picking.batch'].create({'name': 'SHOW/BATCH/001'})
        picking.batch_id = batch
        self.assertEqual(loan.batch_id, batch)
        self.product.weight = 2.0
        self._done(picking, 5)
        self.assertEqual(loan.weight, picking.weight)
        self.assertEqual(loan.shipping_weight, picking.shipping_weight)
        self.assertTrue(loan.weight_uom_name)
        with self.assertRaises(UserError):
            loan.write({'move_type': 'direct'})

    def test_new_tabs_flow_to_bg_only(self):
        operation_date = fields.Datetime.to_datetime('2026-12-01 08:30:00')
        loan = self._loan(
            note='Internal note', custom_note='Showroom note',
            operation_date=operation_date, supervisor_id=self.env.user.id,
            delivery_note='Delivery note', customer_reference='CUSTOMER-001',
            delivery_instructions='Handle with care',
        )
        loan.action_confirm()
        picking = loan.picking_id
        for field_name in ('note', 'custom_note', 'operation_date', 'supervisor_id',
                           'delivery_note', 'customer_reference', 'delivery_instructions'):
            self.assertEqual(picking[field_name], loan[field_name])
        with self.assertRaises(UserError):
            loan.write({'delivery_note': 'Changed after confirm'})
        self._done(picking, 5)
        returned = self._return(loan, 1)
        self.assertFalse(returned.note)
        self.assertFalse(returned.custom_note)
        self.assertFalse(returned.delivery_note)
        self.assertFalse(returned.customer_reference)
        self.assertFalse(returned.delivery_instructions)
        self.assertFalse(returned.supervisor_id)

    def test_location_lock_is_manager_only(self):
        user = self.env['res.users'].create({
            'name': 'Show Loan Stock User', 'login': 'show_loan_stock_user',
            'groups_id': [Command.link(self.env.ref('stock.group_stock_user').id)],
        })
        loan = self._loan()
        with self.assertRaises(AccessError):
            loan.with_user(user).write({'bypass_location_lock': True})
        loan.bypass_location_lock = True
        loan.action_confirm()
        self.assertTrue(loan.picking_id.bypass_location_lock)
        with self.assertRaises(UserError):
            loan.write({'bypass_location_lock': False})
