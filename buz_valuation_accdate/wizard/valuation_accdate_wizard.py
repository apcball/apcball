from datetime import datetime, time, timedelta

import pytz

from odoo import _, fields, models


class ValuationAccDateWizard(models.TransientModel):
    _name = 'buz.valuation.accdate.wizard'
    _description = 'Valuation at Accounting Date'

    date_from = fields.Date(string='Cut-off Start', required=True, default=lambda self: fields.Date.to_date('2026-03-31'),
                            help='Layers dated before this day (Thailand time) are ignored.')
    date_to = fields.Date(string='Valuation at Date', required=True, default=fields.Date.context_today)

    def _start_utc(self):
        tz = pytz.timezone(self.env.user.tz or 'Asia/Bangkok')
        return tz.localize(datetime.combine(self.date_from, time.min)).astimezone(pytz.utc).replace(tzinfo=None)

    def _end_utc(self):
        """First instant after the chosen day in the user's time zone, as naive UTC."""
        tz = pytz.timezone(self.env.user.tz or 'Asia/Bangkok')
        local_end = tz.localize(datetime.combine(self.date_to + timedelta(days=1), time.min))
        return local_end.astimezone(pytz.utc).replace(tzinfo=None)

    def action_open(self):
        self.ensure_one()
        action = self.env['ir.actions.act_window']._for_xml_id('stock_account.stock_valuation_layer_action')
        action.update({
            'name': _('Stock Valuation by Accounting Date (%s - %s)', self.date_from, self.date_to),
            'domain': [('accounting_date', '>=', self._start_utc()), ('accounting_date', '<', self._end_utc())],
            'context': {'group_by': ['warehouse_id'], 'search_default_group_by_warehouse': 0},
        })
        return action
