# -*- coding: utf-8 -*-
"""A posted vendor bill never disappears from the budget."""
from .test_refund_and_cancel import RefundCase


class TestPostedBillRecords(RefundCase):
    """Plan A is closed after the bill was booked in it."""

    def _posted(self, state='used', price=100, move_type='in_invoice'):
        bill = self._bill(due=self.month_a, move_type=move_type)
        if price != 100:
            bill.write({'invoice_line_ids': [
                (1, bill.invoice_line_ids.id, {'price_unit': price})]})
        bill.action_post()
        self._commit_tracking()
        record = self._commitments(bill)
        self.assertEqual((len(record), record.state), (1, 'used'))
        if state == 'reserved':  # as left behind by older code
            record.sudo().write({'state': 'reserved'})
            self._commit_tracking()
        return bill

    def _close_a(self):
        self.plan_a.write({'state': 'closed'})
        self._commit_tracking()

    def _records(self, bill):
        return [(c.state, c.date, c.amount) for c in self._commitments(bill)]

    def _later(self, days=1):
        return self.month_a.replace(day=self.month_a.day + days)

    def _write(self, bill, vals):
        bill.write(vals)
        self._commit_tracking()

    def test_due_date_moved_inside_the_closed_month(self):
        bills = [(state, self._posted(state)) for state in ('used', 'reserved')]
        self._close_a()
        for state, bill in bills:
            self._write(bill, {'invoice_date_due': self._later()})
            self.assertEqual(self._records(bill), [('used', self._later(), 100)], state)

    def test_posted_after_the_plan_of_its_reservation_was_closed(self):
        bill = self._bill(due=self.month_a)
        self._close_a()
        bill.action_post()
        self._commit_tracking()
        self.assertEqual(self._records(bill), [('used', self.month_a, 100)])

    def test_reset_to_draft_and_posted_again(self):
        bill = self._posted('reserved')
        self._close_a()
        bill.button_draft()
        self._commit_tracking()
        self.assertEqual(len(self._records(bill)), 1)
        bill.action_post()
        self._commit_tracking()
        self.assertEqual(self._records(bill), [('used', self.month_a, 100)])

    def test_reset_to_draft_then_due_date_moved_to_a_month_without_plan(self):
        bill = self._posted('reserved')
        self._close_a()
        bill.button_draft()
        self._write(bill, {'invoice_date_due': self.month_none})
        self.assertEqual(len(self._records(bill)), 1)
        bill.action_post()
        self._commit_tracking()
        self.assertEqual(self._records(bill), [('used', self.month_none, 100)])

    def test_moved_from_an_open_month_into_a_closed_one(self):
        bill = self._posted()
        self.plan_b.write({'state': 'closed'})
        self._write(bill, {'invoice_date_due': self.month_b})
        self.assertEqual(self._records(bill), [('used', self.month_b, 100)])
        self.assertEqual((self._total(self.plan_a), self._total(self.plan_b)), (200, 100))

    def test_moved_to_a_month_without_plan_and_booked_once_when_confirmed(self):
        bill = self._posted()
        self._write(bill, {'invoice_date_due': self.month_none})
        self.assertEqual(self._records(bill), [('used', self.month_none, 100)])
        plan = self._create_confirmed_plan(self.month_none, 1000)
        bill._sync_monthly_bill_budget()
        self.assertEqual(self._records(bill), [('used', self.month_none, 100)])
        self.assertEqual(self._total(plan), 100)

    def test_back_into_an_open_month(self):
        bill = self._posted()
        self._close_a()
        self._write(bill, {'invoice_date_due': self.month_b})
        self.assertEqual(self._records(bill), [('used', self.month_b, 100)])

    def test_posted_refund_keeps_its_negative_amount(self):
        bill = self._posted('reserved', move_type='in_refund')
        self._close_a()
        bill._sync_monthly_bill_budget()
        self.assertEqual(self._records(bill), [('used', self.month_a, -100)])

    def test_analytic_without_a_budget_line_keeps_its_record(self):
        other = self.env['account.analytic.account'].create({
            'name': 'Second analytic', 'plan_id': self.analytic_account.plan_id.id})
        line = self.env['monthly.budget.line'].create({
            'plan_id': self.plan_a.id, 'analytic_account_id': other.id, 'percentage': 0.0})
        bill = self._bill(due=self.month_a)
        bill.write({'invoice_line_ids': [(0, 0, {
            'product_id': self.product.id, 'quantity': 1, 'price_unit': 30,
            'tax_ids': [(5, 0, 0)], 'analytic_distribution': {str(other.id): 100}})]})
        bill.action_post()
        self._commit_tracking()
        self.assertEqual(len(self._records(bill)), 2)
        line.unlink()
        bill._sync_monthly_bill_budget()
        self._commit_tracking()
        self.assertEqual(
            sorted((c.analytic_account_id.id, c.state, c.amount) for c in self._commitments(bill)),
            sorted([(self.analytic_account.id, 'used', 100), (other.id, 'used', 30)]))

    def test_analytic_changed_on_a_bill_of_a_closed_month(self):
        other = self.env['account.analytic.account'].create({
            'name': 'Second analytic', 'plan_id': self.analytic_account.plan_id.id})
        self.env['monthly.budget.line'].create({
            'plan_id': self.plan_a.id, 'analytic_account_id': other.id, 'percentage': 0.0})
        bill = self._posted()
        self._close_a()
        line = bill.invoice_line_ids
        self._write(bill, {'invoice_line_ids': [
            (1, line.id, {'analytic_distribution': {str(other.id): 100}})]})
        self.assertEqual(
            [(c.analytic_account_id, c.state, c.amount) for c in self._commitments(bill)],
            [(other, 'used', 100)])
        self.assertEqual(self._total(self.plan_a), 200 - 0)

    def test_cancelling_still_releases(self):
        bill = self._posted()
        self._close_a()
        bill.button_draft()
        bill.button_cancel()
        self._commit_tracking()
        self.assertFalse(self._records(bill))

    def test_warning_before_moving_a_posted_bill(self):
        bill = self._posted()
        message = self.env['monthly.budget.impact']._preview_warning(
            bill, self.month_none)['warning']['message']
        self.assertIn('ไม่ถูกปล่อยยอด', message)
        self.assertNotIn('จะถูกปล่อย', message)

    def test_draft_bill_never_posted_is_still_released(self):
        bill = self._bill(due=self.month_a)
        self._write(bill, {'invoice_date_due': self.month_none})
        self.assertFalse(self._records(bill))
