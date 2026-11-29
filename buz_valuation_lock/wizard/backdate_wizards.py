"""The two backdate wizards are checked before they write anything: they change
journal entries and use raw SQL before they reach the valuation layers."""
from odoo import models


def _move_entries(env, moves):
    Lock = env["buz.valuation.lock"]
    entries = [(move.reference or move.name, move.date)
               for move in moves if move.state == "done"]
    layers = env["stock.valuation.layer"].sudo().search(
        [("stock_move_id", "in", moves.ids)])
    entries += [("มูลค่าสต็อก %s" % (layer.stock_move_id.reference or layer.id),
                 layer.accounting_date or layer.create_date)
                for layer in layers if not Lock._is_new(layer)]
    return entries


class PickingBackDate(models.TransientModel):
    _inherit = "stock.picking.backdate.wiz"

    def change_to_backdate(self):
        Lock = self.env["buz.valuation.lock"]
        if Lock._lock_date():
            pickings = self.picking_ids
            entries = [("วันที่ใหม่ที่เลือก", self.date)] if self.date else []
            entries += [(p.name, p.date_done)
                        for p in pickings if p.state == "done" and p.date_done]
            entries += _move_entries(self.env, pickings.move_ids)
            Lock._guard(entries)
        return super().change_to_backdate()


class MrpBackdateWizard(models.TransientModel):
    _inherit = "mrp.backdate.wizard"

    def action_apply_backdate(self):
        Lock = self.env["buz.valuation.lock"]
        if Lock._lock_date():
            order, unbuild = self.production_id, self.unbuild_id
            moves = (order.move_raw_ids | order.move_finished_ids
                     | unbuild.consume_line_ids | unbuild.produce_line_ids)
            entries = [("วันที่ใหม่ที่เลือก", self.backdate)] if self.backdate else []
            if order.state == "done" and order.date_finished:
                entries.append((order.name, order.date_finished))
            entries += _move_entries(self.env, moves)
            Lock._guard(entries)
        return super().action_apply_backdate()
