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
        company = cls.company_data['company']
        internal_group = cls.env.ref('base.group_user')
        invoice_group = cls.env.ref('account.group_account_invoice')
        manager_group = cls.env.ref('account.group_account_manager')
        cls.invoice_user = cls.env['res.users'].create({
            'name': 'Refund PV Invoice User',
            'login': 'refund_pv_invoice_user',
            'email': 'refund_pv_invoice_user@example.test',
            'groups_id': [fields.Command.set([internal_group.id, invoice_group.id])],
            'company_id': company.id,
            'company_ids': [fields.Command.set([company.id])],
        })
        cls.manager_user = cls.env['res.users'].create({
            'name': 'Refund PV Accounting Manager',
            'login': 'refund_pv_accounting_manager',
            'email': 'refund_pv_accounting_manager@example.test',
            'groups_id': [fields.Command.set([internal_group.id, manager_group.id])],
            'company_id': company.id,
            'company_ids': [fields.Command.set([company.id])],
        })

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

    def test_cancelled_pv_reset_keeps_number_and_cannot_be_deleted(self):
        pv = self._pv(3280.0)
        pv.other_income_dis = 4600.0
        pv.with_user(self.manager_user)._cancel_with_reason('Wrong details')
        action = pv.with_user(self.manager_user).action_reset_to_draft()
        wizard = self.env['buz.customer.refund.pv.state.wizard'].with_user(
            self.manager_user,
        ).with_context(action['context']).create({'reason': 'Correct and reuse this PV'})
        wizard.action_confirm()

        self.assertEqual(pv.state, 'draft')
        self.assertEqual(pv.name, 'PV-PARTIAL-3280.0')
        self.assertTrue(pv.was_cancelled)
        self.assertEqual(pv.other_income_dis, 0.0)
        self.assertTrue(pv.message_ids.filtered(
            lambda message: 'Previous Other Income: 4600' in (message.body or ''),
        ))
        with self.assertRaises(UserError):
            pv.unlink()
        with self.assertRaises(UserError):
            pv.write({'was_cancelled': False})
        pv.action_confirm()
        self.assertEqual(pv.other_income_dis, 0.0)

    def test_cancelled_pv_reset_requires_manager_and_reason(self):
        pv = self._pv(3280.0)
        pv.with_user(self.manager_user)._cancel_with_reason('Wrong details')
        with self.assertRaises(UserError):
            pv.with_user(self.invoice_user).action_reset_to_draft()
        with self.assertRaises(UserError):
            pv.with_user(self.invoice_user)._reset_to_draft_with_reason('Try bypassing wizard')
        with self.assertRaises(UserError):
            pv.with_user(self.manager_user)._reset_to_draft_with_reason('  ')
        self.assertEqual(pv.state, 'cancel')

    def test_cancelled_pv_reset_rejects_reconciled_credit_note(self):
        pv = self._pv(3280.0)
        pv.with_user(self.manager_user)._cancel_with_reason('Wrong details')
        other_pv = self._pv(100.0)
        other_pv.action_confirm()
        self._register(other_pv).action_create_payments()

        with self.assertRaises(UserError):
            pv.with_user(self.manager_user)._reset_to_draft_with_reason('Reopen')
        self.assertEqual(pv.state, 'cancel')

    def test_posted_pv_reset_keeps_existing_invoice_user_access(self):
        pv = self._pv(3280.0)
        pv.action_confirm()
        action = pv.with_user(self.invoice_user).action_reset_to_draft()
        wizard = self.env['buz.customer.refund.pv.state.wizard'].with_user(
            self.invoice_user,
        ).with_context(action['context']).create({'reason': 'Correct details'})
        wizard.action_confirm()
        self.assertEqual(pv.state, 'draft')
        self.assertFalse(pv.was_cancelled)
