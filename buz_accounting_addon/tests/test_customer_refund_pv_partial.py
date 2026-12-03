from odoo import fields
from odoo.exceptions import UserError
from odoo.tests import Form, tagged
from odoo.addons.account.tests.common import AccountTestInvoicingCommon


@tagged('post_install', '-at_install')
class TestCustomerRefundPvPartial(AccountTestInvoicingCommon):

    @classmethod
    def setUpClass(cls, chart_template_ref=None):
        super().setUpClass(chart_template_ref=chart_template_ref)
        cls.credit_note = cls.init_invoice(
            'out_refund', post=True, amounts=[7880.0], taxes=[],
            company=cls.company_data['company'],
        )
        cls.journal = cls.company_data['default_journal_bank']
        cls.method = cls.journal.outbound_payment_method_line_ids[:1]

    def _pv(self, amount, writeoff=False):
        return self.env['buz.customer.refund.pv'].create({
            'name': 'PV-PARTIAL-%s' % amount,
            'partner_id': self.credit_note.partner_id.id,
            'company_id': self.credit_note.company_id.id,
            'credit_note_id': self.credit_note.id,
            'refund_amount': amount,
            'destination_journal_id': self.journal.id,
            'payment_method_line_id': self.method.id,
            'writeoff_remaining': writeoff,
            'other_income_account_id': self.company_data['default_account_revenue'].id if writeoff else False,
            'line_ids': [fields.Command.create({
                'move_id': self.credit_note.id,
                'amount_to_pay_gross': amount,
            })],
        })

    def _register(self, pv):
        action = pv.action_register_refund_payment()
        with Form(self.env['account.payment.register'].with_context(action['context'])) as form:
            return form.save()

    def test_partial_then_final_refund(self):
        first_pv = self._pv(3280.0)
        self.assertEqual(first_pv.remaining_after_refund, 4600.0)
        first_pv.action_confirm()
        self.assertEqual(first_pv.other_income_dis, 0.0)
        wizard = self._register(first_pv)
        self.assertEqual(wizard.amount, 3280.0)
        self.assertEqual(wizard.payment_difference_handling, 'open')
        wizard.action_create_payments()
        self.assertEqual(self.credit_note.amount_residual, 4600.0)
        self.assertEqual(self.credit_note.payment_state, 'partial')
        self.assertFalse(first_pv.payment_ids.mapped('move_id.line_ids').filtered(
            lambda line: line.account_id == self.company_data['default_account_revenue']))

        final_pv = self._pv(4600.0)
        final_pv.action_confirm()
        self._register(final_pv).action_create_payments()
        self.assertEqual(self.credit_note.amount_residual, 0.0)

    def test_explicit_writeoff(self):
        pv = self._pv(3280.0, writeoff=True)
        pv.action_confirm()
        self.assertEqual(pv.other_income_dis, 4600.0)
        self.assertEqual(pv.remaining_after_refund, 0.0)
        wizard = self._register(pv)
        self.assertEqual(wizard.payment_difference_handling, 'reconcile')
        self.assertEqual(wizard.writeoff_account_id, pv.other_income_account_id)
        wizard.action_create_payments()
        self.assertEqual(self.credit_note.amount_residual, 0.0)

    def test_mismatched_payment_handling_is_rejected(self):
        pv = self._pv(3280.0)
        pv.action_confirm()
        wizard = self._register(pv)
        wizard.payment_difference_handling = 'reconcile'
        with self.assertRaises(UserError):
            wizard.action_create_payments()
        self.assertEqual(self.credit_note.amount_residual, 7880.0)

    def test_refund_lines_must_match_approved_amount(self):
        pv = self._pv(3280.0)
        pv.line_ids.amount_to_pay_gross = 7880.0
        with self.assertRaises(UserError):
            pv.action_confirm()
