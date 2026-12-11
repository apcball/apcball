from collections import defaultdict

from odoo import models, _
from odoo.exceptions import UserError
from odoo.tools.float_utils import float_compare, float_is_zero


class ReturnPicking(models.TransientModel):
    _inherit = 'stock.return.picking'

    def _prepare_stock_return_picking_line_vals_from_move(self, stock_move):
        vals = super()._prepare_stock_return_picking_line_vals_from_move(stock_move)
        if stock_move.picking_id.picking_type_code == 'internal':
            vals['quantity'] = max(
                0, stock_move.picking_id._internal_return_limit(
                    stock_move, include_pending=True,
                ),
            )
        return vals

    def _create_returns(self):
        self.ensure_one()
        picking = self.picking_id
        if picking.picking_type_code == 'internal':
            original_moves = picking.move_ids.filtered(
                lambda move: move.state == 'done' and not move.scrapped
            )
            ancestors = self.env['stock.move']
            for move in original_moves:
                sources, chain = picking._internal_return_sources(move)
                ancestors |= chain
            picking._lock_internal_return_sources(ancestors)
            if not any(
                float_compare(
                    picking._internal_return_limit(move, include_pending=True), 0,
                    precision_rounding=move.product_id.uom_id.rounding,
                ) > 0 for move in original_moves
            ):
                raise UserError(_('No quantity remains available for another return on this transfer.'))
            requested = defaultdict(float)
            for line in self.product_return_moves:
                if float_is_zero(line.quantity, precision_rounding=line.uom_id.rounding):
                    continue
                if line.move_id not in original_moves:
                    raise UserError(_('A return line must belong to the original transfer.'))
                uom = line.move_id.product_id.uom_id
                quantity = line.uom_id._compute_quantity(line.quantity, uom)
                requested[line.move_id] += quantity
                if float_compare(quantity, 0, precision_rounding=uom.rounding) <= 0:
                    raise UserError(_(
                        'The return quantity for %s must be positive and cannot exceed the remaining quantity.'
                    ) % line.product_id.display_name)
            for move, quantity in requested.items():
                if float_compare(
                    quantity, picking._internal_return_limit(move, include_pending=True),
                    precision_rounding=move.product_id.uom_id.rounding,
                ) > 0:
                    raise UserError(_(
                        'The return quantity for %s must be positive and cannot exceed the remaining quantity.'
                    ) % move.product_id.display_name)
        return super()._create_returns()
