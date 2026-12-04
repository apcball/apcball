from odoo.tests.common import TransactionCase, tagged


@tagged('post_install', '-at_install')
class TestPrintSequence(TransactionCase):

    def _create_report(self, model_name, name):
        return self.env['ir.actions.report'].create({
            'name': name,
            'model': model_name,
            'report_type': 'qweb-pdf',
            'report_name': 'stock.report_deliveryslip',
            'binding_model_id': self.env['ir.model']._get(model_name).id,
        })

    def _report_ids(self, model_name):
        return [action['id'] for action in
                self.env['ir.actions.actions'].get_bindings(model_name)['report']]

    def test_transfer_order_and_other_models(self):
        first = self._create_report('stock.picking', 'First transfer report')
        second = self._create_report('stock.picking', 'Second transfer report')
        partner_first = self._create_report('res.partner', 'First partner report')
        partner_second = self._create_report('res.partner', 'Second partner report')

        self.assertLess(self._report_ids('stock.picking').index(first.id),
                        self._report_ids('stock.picking').index(second.id))

        second.print_sequence = 10
        partner_second.print_sequence = 10

        self.assertLess(self._report_ids('stock.picking').index(second.id),
                        self._report_ids('stock.picking').index(first.id))
        self.assertLess(self._report_ids('res.partner').index(partner_first.id),
                        self._report_ids('res.partner').index(partner_second.id))
