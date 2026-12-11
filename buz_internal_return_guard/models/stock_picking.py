from collections import defaultdict

from odoo import api, fields, models, _
from odoo.exceptions import UserError
from odoo.tools.float_utils import float_compare


class StockPicking(models.Model):
    _inherit = 'stock.picking'

    internal_return_available = fields.Boolean(compute='_compute_internal_return_available')

    @api.depends('state', 'picking_type_code', 'move_ids.state', 'move_ids.quantity',
                 'move_ids.returned_move_ids.state', 'move_ids.returned_move_ids.quantity',
                 'move_ids.returned_move_ids.product_uom_qty')
    def _compute_internal_return_available(self):
        for picking in self:
            picking.internal_return_available = (
                picking.state == 'done'
                and picking.picking_type_code == 'internal'
                and any(
                    move.state == 'done' and not move.scrapped
                    and float_compare(
                        picking._internal_return_limit(move, include_pending=True), 0,
                        precision_rounding=move.product_id.uom_id.rounding,
                    ) > 0
                    for move in picking.move_ids
                )
            )

    def _internal_return_remaining(self, original_move, include_pending=False):
        uom = original_move.product_id.uom_id
        issued = original_move.product_uom._compute_quantity(original_move.quantity, uom)
        returned = 0.0
        pending = 0.0
        descendants = [(move, 1) for move in original_move.returned_move_ids]
        while descendants:
            move, depth = descendants.pop()
            if move.state == 'done':
                quantity = move.product_uom._compute_quantity(move.quantity, uom)
                returned += quantity if depth % 2 else -quantity
                descendants.extend((child, depth + 1) for child in move.returned_move_ids)
            elif include_pending and move.state != 'cancel' and depth % 2:
                pending += move.product_uom._compute_quantity(move.product_uom_qty, uom)
        return issued - returned - pending

    def _internal_return_sources(self, move):
        """A return consumes capacity on its source and every second ancestor."""
        sources = self.env['stock.move']
        ancestors = self.env['stock.move']
        depth = 0
        while move:
            ancestors |= move
            if depth % 2 == 0:
                sources |= move
            move = move.origin_returned_move_id
            depth += 1
        return sources, ancestors

    def _internal_return_limit(self, move, include_pending=False):
        sources, _ = self._internal_return_sources(move)
        return min(
            self._internal_return_remaining(source, include_pending)
            for source in sources
        )

    def _lock_internal_return_sources(self, moves):
        if not moves:
            return
        # ล็อกรายการต้นทางก่อนอ่านยอดคืน เพื่อกันการ Validate ใบคืนพร้อมกัน
        self.env.cr.execute(
            'SELECT id FROM stock_move WHERE id IN %s ORDER BY id FOR UPDATE',
            [tuple(moves.ids)],
        )
        self.env.invalidate_all()

    def _action_done(self):
        return_moves = self.move_ids.filtered(
            lambda move: move.state not in ('done', 'cancel')
            and move.origin_returned_move_id.picking_id.picking_type_code == 'internal'
        )
        ancestors = self.env['stock.move']
        for move in return_moves:
            sources, chain = self._internal_return_sources(move.origin_returned_move_id)
            ancestors |= chain
        self._lock_internal_return_sources(ancestors)
        requested = defaultdict(float)
        for move in return_moves:
            sources, chain = self._internal_return_sources(move.origin_returned_move_id)
            for source in sources:
                uom = source.product_id.uom_id
                requested[source] += move.product_uom._compute_quantity(move.quantity, uom)
        for source, current_qty in requested.items():
            uom = source.product_id.uom_id
            if float_compare(
                current_qty, self._internal_return_remaining(source),
                precision_rounding=uom.rounding,
            ) > 0:
                raise UserError(_(
                    'The return quantity for %s exceeds the quantity issued but not yet returned.'
                ) % source.product_id.display_name)
        return super()._action_done()
