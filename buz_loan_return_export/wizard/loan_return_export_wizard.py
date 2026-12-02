# -*- coding: utf-8 -*-

from collections import defaultdict
from datetime import datetime, time, timedelta

import pytz

from odoo import _, api, fields, models
from odoo.exceptions import ValidationError
from odoo.osv import expression
from odoo.tools.float_utils import float_compare


class LoanReturnExportWizard(models.TransientModel):
    _name = 'buz.loan.return.export.wizard'
    _description = 'Loan and Return Export Wizard'

    date_from = fields.Date(
        string='วันที่เริ่มต้น',
        required=True,
        default=lambda self: fields.Date.context_today(self).replace(day=1),
    )
    date_to = fields.Date(
        string='วันที่สิ้นสุด',
        required=True,
        default=fields.Date.context_today,
    )
    company_id = fields.Many2one(
        'res.company',
        required=True,
        default=lambda self: self.env.company,
    )

    picking_type_id = fields.Many2one(
        'stock.picking.type',
        string='Operation Type',
        required=True,
    )

    @api.constrains('date_from', 'date_to')
    def _check_date_range(self):
        for wizard in self:
            if wizard.date_from and wizard.date_to and wizard.date_from > wizard.date_to:
                raise ValidationError(_('วันที่เริ่มต้นต้องไม่อยู่หลังวันที่สิ้นสุด'))

    def action_export_xlsx(self):
        self.ensure_one()
        return self.env.ref(
            'buz_loan_return_export.action_loan_return_export_xlsx'
        ).report_action(self)

    def _get_utc_date_bounds(self):
        self.ensure_one()
        user_timezone = pytz.timezone(self.env.user.tz or 'UTC')
        local_start = user_timezone.localize(
            datetime.combine(self.date_from, time.min)
        )
        local_end = user_timezone.localize(
            datetime.combine(self.date_to + timedelta(days=1), time.min)
        )
        utc = pytz.UTC
        return (
            local_start.astimezone(utc).replace(tzinfo=None),
            local_end.astimezone(utc).replace(tzinfo=None),
        )

    @staticmethod
    def _get_source_bg_name(origin):
        """Extract the BG document number from Source Document."""
        if not origin:
            return ''
        if origin.startswith('Return of '):
            origin = origin[len('Return of '):]
        source_name = origin.split('/', 1)[0].strip()
        return source_name if source_name.startswith('BG-') else ''

    def _get_report_data(self):
        self.ensure_one()
        date_start, date_end = self._get_utc_date_bounds()
        picking_model = self.env['stock.picking']
        return_picking_type_ids = (
            self.picking_type_id | self.picking_type_id.return_picking_type_id
        ).ids

        loan_pickings = picking_model.search([
            ('company_id', '=', self.company_id.id),
            ('state', '=', 'done'),
            ('date_done', '>=', date_start),
            ('date_done', '<', date_end),
            ('picking_type_id', '=', self.picking_type_id.id),
            ('name', '=like', 'BG-%'),
        ], order='date_done, name, id')

        return_domain = [
            ('company_id', '=', self.company_id.id),
            ('state', '=', 'done'),
            ('date_done', '<', date_end),
            ('picking_type_id', 'in', return_picking_type_ids),
        ] + expression.OR([
            [('name', '=like', 'RBG/%')],
            [('name', '=like', 'RBG-%')],
        ])
        return_pickings = picking_model.search(
            return_domain + [('date_done', '>=', date_start)],
            order='date_done, name, id',
        )
        balance_return_pickings = picking_model.search(
            return_domain, order='date_done, name, id',
        )
        return_loan_by_move, ambiguous_source_names = self._get_return_loan_map(
            balance_return_pickings
        )

        returned_quantities, return_warnings = self._get_validated_return_quantities(
            balance_return_pickings,
            return_loan_by_move,
            {picking.id for picking in return_pickings},
        )
        loans, loan_warnings = self._get_loan_rows(
            loan_pickings,
            returned_quantities,
            ambiguous_source_names,
        )
        returns, return_row_warnings = self._get_return_rows(
            return_pickings,
            return_warnings,
            return_loan_by_move,
        )

        return {
            'loans': loans,
            'returns': returns,
            'loan_warnings': loan_warnings,
            'return_warnings': return_row_warnings,
        }

    def _get_return_loan_map(self, return_pickings):
        source_names = {
            self._get_source_bg_name(picking.origin)
            for picking in return_pickings
            if any(move.state == 'done' and move.product_id
                   and not move.origin_returned_move_id for move in picking.move_ids)
        } - {''}
        candidates = self.env['stock.picking'].search([
            ('company_id', '=', self.company_id.id),
            ('state', '=', 'done'),
            ('name', 'in', list(source_names)),
        ]) if source_names else self.env['stock.picking'].browse()
        counts = defaultdict(int)
        for picking in candidates:
            counts[picking.name] += 1
        ambiguous_source_names = {
            name for name, count in counts.items() if count > 1
        }
        loan_by_name = {
            picking.name: picking for picking in candidates
            if counts[picking.name] == 1
            and picking.picking_type_id == self.picking_type_id
        }

        loans_by_move = {}
        for picking in return_pickings:
            for move in picking.move_ids:
                if move.state != 'done' or not move.product_id:
                    continue
                loan = (move.origin_returned_move_id.picking_id
                        if move.origin_returned_move_id else
                        loan_by_name.get(self._get_source_bg_name(picking.origin)))
                if (loan and loan.company_id == self.company_id
                        and loan.state == 'done'
                        and loan.picking_type_id == self.picking_type_id
                        and loan.name.startswith('BG-')):
                    loans_by_move[move.id] = loan
        return loans_by_move, ambiguous_source_names

    def _as_user_date(self, value):
        if not value:
            return False
        return fields.Datetime.context_timestamp(self, value).date()

    @staticmethod
    def _product_key(product):
        return (product.default_code or '', product.name or '')

    @staticmethod
    def _partner_key(partner):
        if not partner:
            return ('', '')
        return (partner.ref or '', partner.name or '')

    def _get_validated_return_quantities(
        self,
        return_pickings,
        return_loan_by_move,
        visible_return_ids,
    ):
        """รวมจำนวนคืนที่อ้าง BG และผ่านการตรวจคู่ค้า/สินค้าแล้ว"""
        loan_move_counts = defaultdict(int)
        loan_moves = {}
        for picking in {loan.id: loan for loan in return_loan_by_move.values()}.values():
            for move in picking.move_ids:
                if move.state == 'done' and move.product_id:
                    key = (picking.id, self._product_key(move.product_id))
                    loan_move_counts[key] += 1
                    loan_moves[key] = move

        returned_quantities = defaultdict(float)
        warnings = {}
        for picking in return_pickings:
            for move in picking.move_ids.sorted(
                lambda item: (item.sequence, item.id)
            ):
                loan_picking = return_loan_by_move.get(move.id)
                if not loan_picking:
                    continue

                warning = ''
                if self._partner_key(picking.partner_id) != self._partner_key(
                    loan_picking.partner_id
                ):
                    warning = 'รหัสหรือชื่อลูกค้าใน RBG ไม่ตรงกับ BG จึงไม่นำจำนวนคืนมาหัก'
                elif (move.origin_returned_move_id
                      and move.product_id != move.origin_returned_move_id.product_id):
                    warning = 'สินค้าใน RBG ไม่ตรงกับรายการ BG ต้นทาง จึงไม่นำจำนวนคืนมาหัก'
                else:
                    product_key = self._product_key(move.product_id)
                    loan_key = (loan_picking.id, product_key)
                    if not loan_move_counts.get(loan_key):
                        warning = 'รหัสหรือชื่อสินค้าใน RBG ไม่ตรงกับสินค้าใน BG จึงไม่นำจำนวนคืนมาหัก'
                    elif loan_move_counts[loan_key] > 1:
                        warning = 'BG มีบรรทัดสินค้ารหัสและชื่อเดียวกันซ้ำ จึงระบุจำนวนเหลือแยกบรรทัดไม่ได้'
                    else:
                        returned_quantities[loan_key] += move.product_uom._compute_quantity(
                            move.quantity, loan_moves[loan_key].product_uom,
                        )

                if warning and picking.id in visible_return_ids:
                    warnings[(picking.id, move.id)] = warning

        return returned_quantities, warnings

    def _get_loan_rows(self, pickings, returned_quantities, ambiguous_source_names):
        rows = []
        warnings = []
        for picking in pickings:
            partner = picking.partner_id
            valid_moves = [
                move for move in picking.move_ids.sorted(
                    lambda item: (item.sequence, item.id)
                )
                if move.state == 'done' and move.product_id
            ]
            product_counts = defaultdict(int)
            for move in valid_moves:
                product_counts[self._product_key(move.product_id)] += 1

            for move in valid_moves:
                product = move.product_id
                product_key = self._product_key(product)
                warning = ''
                if picking.name in ambiguous_source_names:
                    remaining = None
                    warning = 'เลข BG ซ้ำในบริษัท จึงระบุยอดคืนที่สร้างด้วย New ไม่ได้'
                elif product_counts[product_key] > 1:
                    remaining = None
                    warning = (
                        'BG มีบรรทัดสินค้ารหัสและชื่อเดียวกันซ้ำ '
                        'จึงเว้นจำนวนเหลือเพื่อไม่เดาการแบ่งยอดคืน'
                    )
                else:
                    remaining = move.quantity - returned_quantities.get(
                        (picking.id, product_key), 0.0
                    )
                    if float_compare(
                        remaining,
                        0.0,
                        precision_rounding=move.product_uom.rounding,
                    ) < 0:
                        warning = 'จำนวนคืนสะสมมากกว่าจำนวนยืม ยอดติดลบแสดงตามจริง'

                rows.append([
                    len(rows) + 1,
                    picking.name or '',
                    self._as_user_date(picking.date_done),
                    (partner.ref or '') if partner else '',
                    (partner.name or '') if partner else '',
                    product.default_code or '',
                    product.name or '',
                    move.quantity,
                    remaining,
                    self._as_user_date(picking.scheduled_date),
                    partner._display_address(without_company=True) if partner else '',
                    picking.location_dest_id.complete_name or '',
                ])
                warnings.append({8: warning} if warning else {})

        return rows, warnings

    def _get_return_rows(self, pickings, warnings_by_move, return_loan_by_move):
        rows = []
        row_warnings = []
        state_selection = dict(
            self.env['stock.picking']._fields['state']._description_selection(self.env)
        )
        for picking in pickings:
            partner = picking.partner_id
            for move in picking.move_ids.sorted(
                lambda item: (item.sequence, item.id)
            ):
                if move.id not in return_loan_by_move:
                    continue
                product = move.product_id
                warning = warnings_by_move.get((picking.id, move.id), '')

                rows.append([
                    len(rows) + 1,
                    picking.name or '',
                    self._as_user_date(picking.create_date),
                    product.default_code or '',
                    product.name or '',
                    move.quantity,
                    (partner.ref or '') if partner else '',
                    (partner.name or '') if partner else '',
                    picking.origin or '',
                    self._as_user_date(picking.scheduled_date),
                    picking.user_id.name or '' if picking.user_id else '',
                    state_selection.get(picking.state, picking.state),
                    self._as_user_date(picking.date_done),
                    picking.department_install or '',
                    picking.notes or '',
                ])
                row_warnings.append({8: warning} if warning else {})

        return rows, row_warnings
