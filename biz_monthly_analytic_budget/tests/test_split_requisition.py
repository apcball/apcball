# -*- coding: utf-8 -*-
"""A requisition split into several orders, and a bill spanning two plans."""
from unittest.mock import patch

from odoo.exceptions import UserError

from .test_budget_fixes import ORDER_DATE_A, ORDER_DATE_B as ORDER_B, BudgetFixCase


class SplitCase(BudgetFixCase):

    def setUp(self):
        super().setUp()
        self.pr = self._create_pr(target=self.month_a, state='waiting_purchase_approval', lines=[
            (0, 0, {'product_id': self.product.id, 'quantity': 1, 'unit_price': 200,
                    'analytic_distribution': {str(self.analytic_account.id): 100}})])
        self._commit_tracking()

    def _child(self, price=100):
        return self._po(self.month_a, price=price, pr_name=self.pr.name)

    def _total(self, plan):
        """Reserved + used on the budget line, the figure the checks use."""
        self._commit_tracking()
        line = plan.budget_line_ids.filtered(
            lambda l: l.analytic_account_id == self.analytic_account)
        return line.reserved_amount + line.used_amount

    def _amount(self, record):
        return sum(self._commitments(record).mapped('amount'))

    def _confirm(self, po):
        if 'approval_state' in po._fields:
            po.write({'approval_state': 'approved'})
        po.with_context(bypass_budget_check=True).button_confirm()
        self._commit_tracking()
        self.assertEqual(po.state, 'purchase')


class TestSplitRequisition(SplitCase):

    def test_requisition_holds_all_drafts_before_any_confirmation(self):
        first, second = self._child(), self._child()
        self.assertEqual(
            (self._amount(self.pr), self._amount(first), self._amount(second)), (200, 0, 0))
        self.assertEqual(self._total(self.plan_a), 200)

    def test_remaining_draft_reserves_its_own_after_confirmation(self):
        first, second = self._child(), self._child()
        self._confirm(first)
        self.assertEqual((self._amount(self.pr), self._amount(second)), (100, 100))
        self.assertEqual(self._total(self.plan_a), 200)
        self.assertEqual(second.monthly_budget_ribbon, 'reserved_ok')
        self.assertFalse(second._pr_covers_budget(self.plan_a, self.analytic_account.id))

    def test_confirming_the_remaining_draft_does_not_double(self):
        first, second = self._child(), self._child()
        self._confirm(first)
        self._confirm(second)
        self.assertEqual((self._amount(self.pr), self._amount(second)), (200, 0))
        self.assertEqual(self._total(self.plan_a), 200)

    def test_exact_budget_passes_and_one_more_blocks(self):
        first, second = self._child(), self._child()
        self._confirm(first)
        filler = self._po(self.month_a, price=800)          # total 1000 of 1000
        second._check_monthly_analytic_budget_limit()
        filler.write({'order_line': [(1, filler.order_line.id, {'price_unit': 801})]})
        self._commit_tracking()
        with self.assertRaises(UserError):
            second._check_monthly_analytic_budget_limit()

    def test_draft_without_own_reservation_is_added_by_the_check(self):
        # Data from before the fix: nothing booked for the second order.
        first, second = self._child(), self._child()
        self._confirm(first)
        self._commitments(second).action_release()
        self._po(self.month_a, price=850)                   # 950 + 100 > 1000
        with self.assertRaises(UserError):
            second._check_monthly_analytic_budget_limit()

    def test_cancel_remaining_draft(self):
        first, second = self._child(), self._child()
        self._confirm(first)
        second.button_cancel()
        self.assertEqual(self._total(self.plan_a), 100)
        self.assertFalse(self._amount(second))

    def test_cancel_confirmed_order_keeps_the_draft(self):
        first, second = self._child(), self._child()
        self._confirm(first)
        first.button_cancel()
        self.assertEqual((self._amount(self.pr), self._amount(second)), (0, 100))
        self.assertEqual(self._total(self.plan_a), 100)

    def test_cancel_one_of_two_confirmed_orders(self):
        orders = [self._child(), self._child(), self._child(50)]
        self._confirm(orders[0])
        self._confirm(orders[1])
        orders[0].button_cancel()
        self.assertEqual((self._amount(self.pr), self._amount(orders[2])), (100, 50))
        self.assertEqual(self._total(self.plan_a), 150)

    def test_cancel_draft_leaves_the_requisition_reservation(self):
        first, _second = self._child(), self._child()
        first.button_cancel()
        self.assertEqual(self._amount(self.pr), 200)

    def test_one_draft_moved_to_another_month(self):
        first, second = self._child(), self._child()
        self._move(first, self.month_b)
        # The requisition date follows the moved order and holds it there; the
        # other order stays in its month with its own reservation.
        self.assertEqual(
            (self._amount(self.pr), self._amount(first), self._amount(second)), (100, 0, 100))
        self.assertEqual((self._total(self.plan_a), self._total(self.plan_b)), (100, 100))

    def test_draft_created_in_another_month_is_not_double_booked(self):
        first = self._child()
        second = self._auto_po(ORDER_B, requisition_order=self.pr.name)
        self.assertEqual((self._amount(self.pr), self._amount(first), self._amount(second)),
                         (100, 0, 100))
        self.assertEqual((self._total(self.plan_a), self._total(self.plan_b)), (100, 100))

    def test_requisition_date_moves_all_drafts_once(self):
        first, second = self._child(), self._child()
        self._move(self.pr, self.month_b)
        self.assertEqual((self._total(self.plan_a), self._total(self.plan_b)), (0, 200))

    def test_requisition_date_after_split(self):
        first, second = self._child(), self._child()
        self._confirm(first)
        self._move(self.pr, self.month_b)
        self.assertEqual((self._total(self.plan_a), self._total(self.plan_b)), (0, 200))

    def test_billing_the_confirmed_order_keeps_the_total(self):
        first, second = self._child(), self._child()
        self._confirm(first)
        bill = self._bill(po=first, due=self.month_a)
        self.assertEqual(self._total(self.plan_a), 200)
        self.assertEqual(self._amount(second), 100)

    def test_plan_resync_and_recompute_do_not_double(self):
        first, second = self._child(), self._child()
        self._confirm(first)
        self.plan_a._sync_existing_reservations()
        self.assertEqual(self._total(self.plan_a), 200)
        self.plan_a.action_recompute_budget()
        self.assertEqual(self._total(self.plan_a), 200)

    def test_plan_resync_when_a_draft_holds_the_amount(self):
        first, second = self._child(), self._child()
        self._move(first, self.month_b)
        self.plan_a._sync_existing_reservations()
        self.plan_b._sync_existing_reservations()
        self.assertEqual((self._total(self.plan_a), self._total(self.plan_b)), (100, 100))

    def test_order_waiting_for_approval_is_not_double_booked(self):
        first, second = self._child(), self._child()
        first.write({'state': 'to approve'})
        first._consume_monthly_analytic_budget()
        self._confirm(second)
        self.assertEqual(self._total(self.plan_a), 200)
        self.assertEqual(self._amount(self.pr), 200)

    def test_warning_counts_only_the_order_that_moves(self):
        first, _second = self._child(), self._child()
        self._po(self.month_b, price=850)
        message = self.env['monthly.budget.impact']._preview_warning(
            first.new({'payment_date': self.month_b}, origin=first),
            self.month_b)['warning']['message']
        self.assertIn('ยอดจองที่เกี่ยวข้อง 100.00', message)
        self.assertIn('หลังย้าย 50.00', message)
        self._move(first, self.month_b)
        self.assertEqual(self._total(self.plan_b), 950)

    def test_warning_after_split_ignores_the_requisition_amount(self):
        first, second = self._child(), self._child()
        self._confirm(first)
        message = self.env['monthly.budget.impact']._preview_warning(
            second.new({'payment_date': self.month_b}, origin=second),
            self.month_b)['warning']['message']
        self.assertIn('ยอดจองที่เกี่ยวข้อง 100.00', message)
        self._move(second, self.month_b)
        body = ' '.join(self._messages(second).mapped('body'))
        self.assertNotIn('ยอดจองไม่ได้ย้ายตาม', body)

    def test_buyer_without_budget_rights_can_edit_a_split_order(self):
        first, second = self._child(), self._child()
        self._confirm(first)
        self._commitments(second).action_release()
        buyer = self.env['res.users'].create({
            'name': 'Buyer Split', 'login': 'buyer_split_fix', 'email': 'split@example.com',
            'groups_id': [(6, 0, [self.env.ref('base.group_user').id,
                                  self.env.ref('purchase.group_purchase_user').id])],
        })
        self.env.invalidate_all()
        second.with_user(buyer).write({
            'order_line': [(1, second.order_line.id, {'name': 'edited'})]})
        self.assertEqual(self._amount(second), 100)


class TestUnorderedRequisitionAmount(SplitCase):
    """The part of a requisition that has no order yet must stay reserved."""

    def _other_month_child(self, price=100):
        po = self._auto_po(ORDER_B, price=price, requisition_order=self.pr.name)
        self._commit_tracking()
        return po

    def _picture(self, *orders):
        return [self._amount(self.pr)] + [self._amount(po) for po in orders]

    def test_first_order_created_in_another_month(self):
        first = self._other_month_child()
        self.assertEqual(self._picture(first), [100, 100])
        self.assertEqual((self._total(self.plan_a), self._total(self.plan_b)), (100, 100))
        second = self._child()
        self.assertEqual(self._picture(first, second), [100, 100, 0])
        self.assertEqual((self._total(self.plan_a), self._total(self.plan_b)), (100, 100))

    def test_first_order_moved_before_the_others_exist(self):
        first = self._child()
        self._move(first, self.month_b)
        # The requisition date follows the order and holds both parts there.
        self.assertEqual(self._picture(first), [200, 0])
        self.assertEqual((self._total(self.plan_a), self._total(self.plan_b)), (0, 200))

    def test_changing_the_amount_of_the_order(self):
        first = self._other_month_child()
        for price, left in ((150, 50), (60, 140), (250, 0), (100, 100)):
            first.write({'order_line': [(1, first.order_line.id, {'price_unit': price})]})
            self._commit_tracking()
            self.assertEqual(self._picture(first), [left, price], price)

    def test_cancelling_the_order_gives_the_amount_back(self):
        first = self._other_month_child()
        first.button_cancel()
        self._commit_tracking()
        self.assertEqual(self._picture(first), [200, 0])

    def test_order_moved_back_to_the_requisition_month(self):
        first = self._other_month_child()
        self._move(first, self.month_a)
        self.assertEqual(self._picture(first), [200, 0])
        self.assertEqual((self._total(self.plan_a), self._total(self.plan_b)), (200, 0))

    def test_rest_too_small_for_the_next_order(self):
        first = self._other_month_child(150)
        second = self._child(100)
        self.assertEqual(self._picture(first, second), [0, 150, 100])
        self.assertEqual((self._total(self.plan_a), self._total(self.plan_b)), (100, 150))

    def test_rest_large_enough_for_the_next_order(self):
        first = self._other_month_child(150)
        second = self._child(30)
        self.assertEqual(self._picture(first, second), [50, 150, 0])

    def test_confirming_after_an_order_took_its_share(self):
        first = self._other_month_child()
        second = self._child()
        self._confirm(second)
        self.assertEqual(self._picture(first, second), [100, 100, 0])
        self.assertEqual((self._total(self.plan_a), self._total(self.plan_b)), (100, 100))

    def test_plan_recompute_keeps_one_booking(self):
        first = self._other_month_child()
        for plan in (self.plan_a, self.plan_b):
            plan._sync_existing_reservations()
        self.assertEqual((self._total(self.plan_a), self._total(self.plan_b)), (100, 100))
        self.plan_a.action_recompute_budget()
        self.assertEqual((self._total(self.plan_a), self._total(self.plan_b)), (100, 100))

    def test_many_orders_settle(self):
        orders = [self._other_month_child(20)] + [self._child(20) for _i in range(9)]
        self.assertEqual((self._total(self.plan_a), self._total(self.plan_b)), (180, 20))
        self._move(self.pr, self.month_b)
        self.assertEqual((self._total(self.plan_a), self._total(self.plan_b)), (0, 200))
        self.assertEqual(sum(self._amount(po) for po in orders) + self._amount(self.pr), 200)
        self._move(orders[3], self.month_a)
        self.assertEqual((self._total(self.plan_a), self._total(self.plan_b)), (20, 180))

    def test_warning_includes_the_unordered_part(self):
        self.pr.write({'requisition_order_ids': [
            (1, self.pr.requisition_order_ids.id, {'unit_price': 300})]})
        first, _second = self._child(), self._child()
        message = self.env['monthly.budget.impact']._preview_warning(
            first.new({'payment_date': self.month_b}, origin=first),
            self.month_b)['warning']['message']
        self.assertIn('ยอดจองที่เกี่ยวข้อง 200.00', message)
        self._move(first, self.month_b)
        self.assertEqual((self._total(self.plan_a), self._total(self.plan_b)), (100, 200))


class TestReportRefresh(SplitCase):
    """The report view is refreshed once per transaction, not once per change."""

    def test_many_changes_refresh_the_view_once(self):
        self._commit_tracking()
        Report = type(self.env['monthly.budget.report'])
        with patch.object(Report, 'refresh_materialized_view', autospec=True) as refresh:
            # No helper here: those flush the transaction themselves.
            orders = [self.env['purchase.order'].create({
                'partner_id': self.partner.id, 'requisition_order': self.pr.name,
                'date_order': order_date, 'order_line': self._lines(20),
            }) for order_date in [ORDER_B] + [ORDER_DATE_A] * 4]
            self.env.flush_all()
            self.assertFalse(refresh.called)
            self.env.cr.precommit.run()
            self.assertEqual(refresh.call_count, 1)
            # The next transaction schedules a new refresh.
            orders[0].button_cancel()
            self.env.flush_all()
            self.env.cr.precommit.run()
            self.assertEqual(refresh.call_count, 2)

    def test_view_shows_the_reservation_after_the_flush(self):
        self._child()
        self._commit_tracking()
        self.env.cr.execute(
            'SELECT COALESCE(SUM(amount), 0) FROM monthly_budget_report_mv '
            "WHERE plan_id = %s AND entry_type = 'reserved'", [self.plan_a.id])
        self.assertEqual(float(self.env.cr.fetchone()[0]), 200.0)


class TestBillAcrossTwoPlans(BudgetFixCase):

    def setUp(self):
        super().setUp()
        self.plan_other = self.env['monthly.budget.plan'].create({
            'month': str(self.month_a.month), 'year': str(self.month_a.year),
            'company_id': self.env.company.id, 'total_budget': 1000})
        self.env['monthly.budget.line'].create({
            'plan_id': self.plan_other.id,
            'analytic_account_id': self.analytic_account_2.id, 'percentage': 100.0})
        self.plan_other.action_confirm()

    def _two_plan_bill(self):
        bill = self.env['account.move'].create({
            'move_type': 'in_invoice', 'partner_id': self.partner.id,
            'invoice_date': self.month_a, 'invoice_date_due': self.month_a,
            'invoice_line_ids': [(0, 0, {
                'product_id': self.product.id, 'quantity': 1, 'price_unit': price,
                'tax_ids': [(5, 0, 0)],
                'analytic_distribution': {str(account.id): 100},
            }) for account, price in ((self.analytic_account, 100),
                                      (self.analytic_account_2, 200))]})
        self._commit_tracking()
        return bill

    def _booked(self, bill):
        return sorted((c.analytic_account_id.id, c.amount, c.state)
                      for c in self._commitments(bill))

    def _expected(self, state):
        return sorted([(self.analytic_account.id, 100.0, state),
                       (self.analytic_account_2.id, 200.0, state)])

    def test_draft_and_posted_bill_book_both_plans(self):
        bill = self._two_plan_bill()
        self.assertEqual(self._booked(bill), self._expected('reserved'))
        bill.action_post()
        self._commit_tracking()
        self.assertEqual(self._booked(bill), self._expected('used'))

    def test_removed_line_releases_only_its_account(self):
        bill = self._two_plan_bill()
        line = bill.invoice_line_ids.filtered(lambda l: l.price_unit == 200)
        bill.write({'invoice_line_ids': [(2, line.id)]})
        self._commit_tracking()
        self.assertEqual(self._booked(bill), [(self.analytic_account.id, 100.0, 'reserved')])

    def test_resync_of_one_plan_keeps_the_other(self):
        bill = self._two_plan_bill()
        self.plan_other._sync_existing_reservations()
        self.assertEqual(self._booked(bill), self._expected('reserved'))
