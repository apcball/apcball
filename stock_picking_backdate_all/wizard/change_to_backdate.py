# -*- coding: utf-8 -*-

from odoo import models, fields, api, _
from odoo.exceptions import UserError
from datetime import date, datetime, timedelta
import logging
_logger = logging.getLogger(__name__)

# "Backdate: Future Only" users may set at most today + this many days.
FUTURE_ONLY_MAX_DAYS = 1

class StockPickingInherit(models.Model):
    _inherit = 'stock.picking'

    def _set_scheduled_date(self):
        for picking in self:
            picking.move_ids.write({'date': picking.scheduled_date})


class PickingBackDate(models.TransientModel):
    _name = 'stock.picking.backdate.wiz'
    _description = "Picking Backdate Wizard"

    date = fields.Datetime('Date', default=fields.Datetime.now)
    picking_ids = fields.Many2many('stock.picking')

    def change_to_backdate_wizard(self):
        active_ids = self.env.context.get('active_ids')
        active_record = self.env[self.env.context.get('active_model')].browse(self.env.context.get('active_id'))

        return{
                'name': 'Backdate Transfer',
                'res_model': 'stock.picking.backdate.wiz',
                'view_mode': 'form',
                'view_id': self.env.ref('stock_picking_backdate_all.stock_picking_backdate_wiz_view_form').id,
                'context': {
                    'default_picking_ids': [(6, 0, active_ids)],
                },
                'target': 'new',
                'type': 'ir.actions.act_window'
            }
    
    def _check_backdate_allowed(self):
        """Future-only users cannot move a picking to a day before today."""
        self.ensure_one()
        if self.env.user.has_group(
                'stock_picking_backdate_all.stock_picking_backdate_assign_group'):
            return
        if not self.date:
            raise UserError(_("Please select a date."))
        target_day = fields.Datetime.context_timestamp(self, self.date).date()
        today = fields.Date.context_today(self)
        if target_day < today:
            raise UserError(_(
                "You can only backdate to today or a future date. "
                "Backdating to the past requires the 'Backdate: Past & Future' group."))
        if target_day > today + timedelta(days=FUTURE_ONLY_MAX_DAYS):
            raise UserError(_(
                "You can only set a date up to %s day(s) ahead (until tomorrow). "
                "A later date requires the 'Backdate: Past & Future' group.",
                FUTURE_ONLY_MAX_DAYS))

    def _check_backdate_pickings_done(self):
        """Only done transfers can be backdated.

        Validating a transfer stamps its effective date and move dates with the
        current time, so a backdate applied before validation is silently lost.
        """
        self.ensure_one()
        unfinished = self.picking_ids.filtered(lambda p: p.state != 'done')
        if unfinished:
            raise UserError(_(
                "เปลี่ยนวันที่ย้อนหลังได้เฉพาะเอกสารที่ Done แล้วเท่านั้น "
                "กรุณา Validate เอกสารก่อน แล้วจึงเปลี่ยนวันที่\n%s",
                "\n".join("• %s" % name for name in unfinished.mapped('name'))))

    def _check_backdate_negative_stock(self):
        """Return the shortage warning, or raise when negative stock is blocked.

        All selected pickings are evaluated together. See
        stock.move.line._check_backdate_negative_stock.
        """
        self.ensure_one()
        return self.env['stock.move.line'].sudo().search(
            [('move_id.picking_id', 'in', self.picking_ids.ids)]
        )._check_backdate_negative_stock(self.date)

    def change_to_backdate(self):
        self._check_backdate_allowed()
        self._check_backdate_pickings_done()
        warning = self._check_backdate_negative_stock()

        for picking in self.picking_ids:
            old_date = picking.date_done
            
            moveObj = self.env['stock.move'].search([('picking_id','=',picking.id)])
            accmoveObj = self.env['account.move'].search([('stock_move_id','in',moveObj.ids)])
            for acc_mv in accmoveObj:
                # Keep the entry's number. Clearing `name` before re-posting
                # makes Odoo allocate a fresh one from the sequence, so the
                # document silently changes number every time it is backdated.
                acc_mv.button_draft()
                acc_mv.date = self.date
                acc_mv.action_post()

            for move in moveObj:
                move.update({
                    'date':self.date,
                })
                # stock_valuation_layer.create_date is deliberately NOT touched
                # here. It is the key stock.valuation.layer._run_fifo() orders
                # its candidate queue by, so rewriting it silently reorders the
                # FIFO queue after the fact - layers that were already consumed
                # at their original cost end up behind a receipt that did not
                # exist when they were consumed. 11,286 layers on production
                # have an id order that disagrees with their create_date order
                # because of this.
                #
                # The valuation reports bucket by accounting date, which is
                # derived from move.date (set just above), so backdating still
                # lands the transaction in the right period. See
                # ACCOUNTING_DATE_CTE in
                # stock_fifo_valuation_report/reports/stock_fifo_valuation_report.py.

                # accounting_date is the period-facing date on the layer; it is
                # what the Stock Valuation list and the FIFO valuation reports
                # read, and it is safe to move because the FIFO queue does not
                # order by it. See stock_fifo_by_location/models/
                # stock_valuation_layer.py.
                # sudo: backdate users hold the wizard's own group, not
                # necessarily read or write access on stock.valuation.layer.
                layers = self.env['stock.valuation.layer'].sudo().search(
                    [('stock_move_id', '=', move.id)])
                if layers:
                    layers.write({'accounting_date': self.date})

                movelineObj = self.env['stock.move.line'].search([('move_id','=',move.id)])

                for move_line in movelineObj:
                  move_line.update({
                    'date':self.date,
                })  
            picking.update({
                'scheduled_date':self.date,
            })
            picking.write({
                'date_done':self.date,
            })
            self.env['stock.backdate.log']._log_backdate(
                picking, old_date, self.date, moveObj, warning=warning)
                