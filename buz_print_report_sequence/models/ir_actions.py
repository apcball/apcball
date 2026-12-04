from odoo import api, fields, models


class IrActionsReport(models.Model):
    _inherit = 'ir.actions.report'

    print_sequence = fields.Integer(
        string='Print Menu Sequence',
        default=100,
        help='Lower numbers appear first in the Print menu of transfers.',
    )


class IrActionsActions(models.Model):
    _inherit = 'ir.actions.actions'

    @api.model
    def get_bindings(self, model_name):
        bindings = super().get_bindings(model_name)
        if model_name != 'stock.picking' or not bindings.get('report'):
            return bindings

        sequences = {
            report['id']: report['print_sequence']
            for report in self.env['ir.actions.report'].sudo().search_read(
                [('id', 'in', [action['id'] for action in bindings['report']])],
                ['print_sequence'],
            )
        }
        bindings['report'].sort(key=lambda action: sequences.get(action['id'], 100))
        return bindings
