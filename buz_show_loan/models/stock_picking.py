from collections import defaultdict

from odoo import api, fields, models, _
from odoo.exceptions import ValidationError
from odoo.tools.float_utils import float_compare

from .show_loan import operation_marker


class StockPicking(models.Model):
    _inherit = 'stock.picking'

    show_loan_id = fields.Many2one('buz.show.loan', index=True, copy=True, check_company=True)
    show_loan_role = fields.Selection(
        [('loan', 'Show Loan'), ('return', 'Show Return')], copy=True, index=True,
    )

    def _check_show_loan_route(self):
        for picking in self.filtered(lambda record: record.show_loan_role == 'loan'):
            loan = picking.show_loan_id
            if (not loan or picking.location_id != loan.location_id
                    or picking.location_dest_id != loan.location_dest_id):
                raise ValidationError(_('The Show Loan Transfer locations must match the loan.'))
            for move in picking.move_ids.filtered(lambda record: record.state != 'cancel'):
                if (move.location_id != picking.location_id
                        or move.location_dest_id != picking.location_dest_id):
                    raise ValidationError(_('The Show Loan operation locations must match the transfer.'))
            (picking.move_line_ids | picking.move_ids.move_line_ids)._check_show_loan_detail_locations()

    @api.constrains('show_loan_id', 'show_loan_role', 'location_id', 'location_dest_id')
    def _constrain_show_loan_route(self):
        self._check_show_loan_route()

    def write(self, vals):
        if {'show_loan_id', 'show_loan_role'} & vals.keys():
            for picking in self.filtered(lambda record: record.show_loan_role == 'loan'):
                if ('show_loan_id' in vals and vals['show_loan_id'] != picking.show_loan_id.id
                        or 'show_loan_role' in vals and vals['show_loan_role'] != 'loan'):
                    raise ValidationError(_('The Show Loan Transfer link cannot be changed.'))
        return super().write(vals)

    def _action_done(self):
        self._check_show_loan_route()
        returns = self.filtered(lambda picking: picking.show_loan_role == 'return')
        for loan_id in sorted(set(returns.mapped('show_loan_id').ids)):
            self.env.cr.execute('SELECT id FROM buz_show_loan WHERE id = %s FOR UPDATE', [loan_id])
        if returns:
            self.env.invalidate_all()
        actual_by_line = defaultdict(float)
        for picking in returns:
            loan = picking.show_loan_id
            if (not loan or picking.company_id != loan.company_id
                    or picking.location_id != loan.location_dest_id
                    or picking.location_dest_id.complete_name != 'FG40/Stock'
                    or 'RBG' not in operation_marker(picking.picking_type_id)
                    or picking.origin != loan.picking_id.name):
                raise ValidationError(_('This RBG Transfer does not match its show loan.'))
            for move in picking.move_ids.filtered(lambda move: move.state != 'cancel'):
                line = move.show_loan_line_id
                if not line or line.loan_id != loan or move.product_id != line.product_id:
                    raise ValidationError(_('Every RBG product must match a line of its show loan.'))
                actual_by_line[line] += move.product_uom._compute_quantity(move.quantity, line.uom_id)
        for line, actual in actual_by_line.items():
            if float_compare(actual, line.qty_issued - line.qty_returned,
                             precision_rounding=line.uom_id.rounding) > 0:
                raise ValidationError(_('RBG quantity exceeds the quantity issued but not yet returned.'))
        return super()._action_done()


class StockMove(models.Model):
    _inherit = 'stock.move'

    show_loan_line_id = fields.Many2one('buz.show.loan.line', index=True, copy=True)

    @api.constrains('picking_id', 'location_id', 'location_dest_id')
    def _constrain_show_loan_route(self):
        for move in self.filtered(lambda record: record.picking_id.show_loan_role == 'loan'):
            if (move.location_id != move.picking_id.location_id
                    or move.location_dest_id != move.picking_id.location_dest_id):
                raise ValidationError(_('The Show Loan operation locations must match the transfer.'))


class StockMoveLine(models.Model):
    _inherit = 'stock.move.line'

    def _check_show_loan_detail_locations(self):
        for line in self:
            picking = line.move_id.picking_id or line.picking_id
            if picking.show_loan_role != 'loan':
                continue
            if (not line.location_id.parent_path
                    or not line.location_dest_id.parent_path
                    or line.picking_id and line.picking_id != picking
                    or not line.location_id.parent_path.startswith(picking.location_id.parent_path)
                    or not line.location_dest_id.parent_path.startswith(picking.location_dest_id.parent_path)):
                raise ValidationError(_(
                    'Show Loan detailed locations must stay within the loan source and destination.'
                ))

    @api.constrains('picking_id', 'move_id', 'location_id', 'location_dest_id')
    def _constrain_show_loan_detail_locations(self):
        self._check_show_loan_detail_locations()

    def write(self, vals):
        if {'location_id', 'location_dest_id'} & vals.keys():
            for line in self.filtered(lambda record: (record.move_id.picking_id or record.picking_id).show_loan_role == 'loan'
                                      and record.state == 'done'):
                if ('location_id' in vals and vals['location_id'] != line.location_id.id
                        or 'location_dest_id' in vals and vals['location_dest_id'] != line.location_dest_id.id):
                    raise ValidationError(_('Done Show Loan detailed locations cannot be changed.'))
        return super().write(vals)
