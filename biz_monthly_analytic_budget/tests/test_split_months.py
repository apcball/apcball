# -*- coding: utf-8 -*-
"""Orders of one requisition that pay in different months."""
from dateutil.relativedelta import relativedelta

from .test_refund_and_cancel import RefundCase


class SplitMonthCase(RefundCase):
    """The requisition of the set-up asks for 200 in month A."""

    def setUp(self):
        super().setUp()
        self.month_c = self.month_b + relativedelta(months=1)
        self.plan_c = self._create_confirmed_plan(self.month_c, 1000)

    def _order_in(self, date, price=100, quantity=1):
        po = self._po(date, price=price, pr_name=self.pr.name)
        if quantity != 1:
            po.write({'order_line': [(1, po.order_line.id, {'product_qty': quantity})]})
            self._commit_tracking()
        return po

    def _totals(self):
        return tuple(self._total(plan) for plan in (self.plan_a, self.plan_b, self.plan_c))

    def _two_months(self):
        first = self._order_in(self.month_a, 100)
        second = self._order_in(self.month_b, 70)
        self.assertEqual((first.payment_date, second.payment_date), (self.month_a, self.month_b))
        self._confirm(first)
        self._confirm(second)
        return first, second


class TestOrdersInDifferentMonths(SplitMonthCase):

    def test_each_order_stays_in_its_month(self):
        self._two_months()
        self.assertEqual(self._totals(), (100, 70, 0))
        self.assertEqual(self._reserved(self.pr), [(self.month_a, 100), (self.month_b, 70)])

    def test_confirmation_order_does_not_matter(self):
        first = self._order_in(self.month_a, 100)
        second = self._order_in(self.month_b, 70)
        self._confirm(second)
        self._confirm(first)
        self.assertEqual(self._totals(), (100, 70, 0))

    def test_cancelling_the_requisition_keeps_the_months(self):
        self._two_months()
        self.pr.action_cancel_requisition()
        self._commit_tracking()
        self.assertEqual(self._totals(), (100, 70, 0))

    def test_cancelling_one_order(self):
        first, second = self._two_months()
        first.button_cancel()
        self._commit_tracking()
        self.assertEqual(self._totals(), (0, 70, 0))
        self.assertEqual(self._reserved(self.pr), [(self.month_b, 70)])

    def test_billing_one_order_leaves_the_other_month(self):
        first = self._order_in(self.month_a, 100, quantity=2)
        second = self._order_in(self.month_b, 70)
        self._confirm(first)
        self._confirm(second)
        self.assertEqual(self._totals(), (200, 70, 0))
        self._vendor_move(first, 1)
        self.assertEqual(self._totals(), (200, 70, 0))
        self.assertEqual(self._reserved(self.pr), [(self.month_a, 100), (self.month_b, 70)])

    def test_moving_one_order_moves_only_its_amount(self):
        first, second = self._two_months()
        self._move(second, self.month_c)
        self.assertEqual(first.payment_date, self.month_a)
        self.assertEqual(self._totals(), (100, 0, 70))

    def test_moving_one_order_into_the_month_of_the_other_and_back(self):
        first, second = self._two_months()
        self._move(second, self.month_a)
        self.assertEqual(self._totals(), (170, 0, 0))
        self.assertEqual(len(self._reserved(self.pr)), 1)
        self._move(second, self.month_c)
        self.assertEqual(self._totals(), (100, 0, 70))

    def test_moving_one_order_to_a_month_without_plan(self):
        first, second = self._two_months()
        self._move(second, self.month_none)
        self.assertEqual(self._totals(), (100, 0, 0))
        self.assertEqual(self._reserved(self.pr), [(self.month_a, 100)])
        plan = self._create_confirmed_plan(self.month_none, 1000)
        self.assertEqual((self._total(self.plan_a), self._total(plan)), (100, 70))

    def test_moving_the_requisition_moves_every_order(self):
        first, second = self._two_months()
        self._move(self.pr, self.month_c)
        self.assertEqual((first.payment_date, second.payment_date), (self.month_c, self.month_c))
        self.assertEqual(self._totals(), (0, 0, 170))
        self.assertEqual(len(self._reserved(self.pr)), 1)

    def test_moving_the_requisition_to_a_month_without_plan(self):
        self._two_months()
        self._move(self.pr, self.month_none)
        self.assertEqual(self._totals(), (0, 0, 0))
        self.assertFalse(self._reserved(self.pr))

    def test_merged_reservation_from_before_is_split(self):
        first, second = self._two_months()
        records = self._commitments(self.pr).sorted('date')
        records[1].sudo().action_release()
        records[0].sudo().write({'amount': 170, 'date': self.month_b})
        self._commit_tracking()
        self.assertEqual(self._totals(), (0, 170, 0))
        first._consume_monthly_analytic_budget()
        self.assertEqual(self._totals(), (100, 70, 0))

    def test_fully_billed_analytic_is_cleared_next_to_an_open_one(self):
        other = self.env['account.analytic.account'].create({
            'name': 'Second analytic', 'plan_id': self.analytic_account.plan_id.id})
        self.env['monthly.budget.line'].create({
            'plan_id': self.plan_a.id, 'analytic_account_id': other.id, 'percentage': 0.0})
        po = self._po(self.month_a, price=100)
        po.write({'order_line': [(0, 0, {
            'product_id': self.product.id, 'product_qty': 1, 'price_unit': 30,
            'taxes_id': [(5, 0, 0)], 'analytic_distribution': {str(other.id): 100}})]})
        self._commit_tracking()
        self._confirm(po)
        first_line = po.order_line.filtered(lambda l: l.price_unit == 100)
        bill = self.env['account.move'].create({
            'move_type': 'in_invoice', 'partner_id': self.partner.id,
            'invoice_date': self.month_a, 'invoice_date_due': self.month_a,
            'invoice_line_ids': [(0, 0, {
                'product_id': self.product.id, 'quantity': 1, 'price_unit': 100,
                'tax_ids': [(5, 0, 0)], 'purchase_line_id': first_line.id,
                'analytic_distribution': {str(self.analytic_account.id): 100}})]})
        bill.action_post()
        self._commit_tracking()
        held = {c.analytic_account_id: c.amount for c in self._commitments(po)}
        self.assertEqual((held.get(self.analytic_account, 0), held.get(other, 0)), (0, 30))


class TestCancellingNextToAClosedMonth(SplitMonthCase):
    """What a closed month holds for the other orders cannot be booked again."""

    def _close_a(self):
        self.plan_a.write({'state': 'closed'})
        self._commit_tracking()

    def test_cancelling_the_requisition(self):
        self._two_months()
        self._close_a()
        self.pr.action_cancel_requisition()
        self._commit_tracking()
        self.assertEqual(self._totals(), (100, 70, 0))

    def test_cancelling_the_order_of_the_open_month(self):
        first, second = self._two_months()
        self._close_a()
        second.button_cancel()
        self._commit_tracking()
        self.assertEqual(self._totals(), (100, 0, 0))

    def test_cancelling_the_order_of_the_closed_month(self):
        first, second = self._two_months()
        self._close_a()
        first.button_cancel()
        self._commit_tracking()
        self.assertEqual(self._totals(), (0, 70, 0))

    def test_cancelling_one_of_two_orders_in_the_closed_month(self):
        first = self._order_in(self.month_a, 100)
        second = self._order_in(self.month_a, 30)
        self._confirm(first)
        self._confirm(second)
        self._close_a()
        second.button_cancel()
        self._commit_tracking()
        self.assertEqual(self._totals(), (100, 0, 0))

    def test_cancelling_the_last_order_releases_everything(self):
        first = self._order_in(self.month_a, 100)
        self._confirm(first)
        self._close_a()
        first.button_cancel()
        self._commit_tracking()
        self.assertEqual(self._totals(), (0, 0, 0))

    def test_billing_the_open_month_leaves_the_closed_one(self):
        first = self._order_in(self.month_a, 100)
        second = self._order_in(self.month_b, 70)
        self._confirm(first)
        self._confirm(second)
        self._close_a()
        second._consume_monthly_analytic_budget()
        self.assertEqual(self._totals(), (100, 70, 0))


class TestClosedMonthWithTwoOrders(SplitMonthCase):
    """Orders of 100 and 30 in month A, whose plan is closed afterwards.
    Whatever happens to the bigger one, 130 stays on record in total."""

    def _two_orders(self, close=True):
        first = self._order_in(self.month_a, 100)
        second = self._order_in(self.month_a, 30)
        self._confirm(first)
        self._confirm(second)
        self.assertEqual(self._totals(), (130, 0, 0))
        if close:
            self._close()
        return first, second

    def _close(self):
        self.plan_a.write({'state': 'closed'})
        self._commit_tracking()

    def _bill_due(self, po, due, post=True):
        bill = self.env['account.move'].create({
            'move_type': 'in_invoice', 'partner_id': self.partner.id,
            'invoice_date': self.month_a, 'invoice_date_due': due,
            'invoice_line_ids': [(0, 0, {
                'product_id': self.product.id, 'quantity': 1,
                'price_unit': po.order_line.price_unit, 'tax_ids': [(5, 0, 0)],
                'purchase_line_id': po.order_line.id,
                'analytic_distribution': {str(self.analytic_account.id): 100}})]})
        self._commit_tracking()
        if post:
            bill.action_post()
            self._commit_tracking()
        return bill

    def _again(self, *orders):
        for order in orders:
            order._consume_monthly_analytic_budget()
        self._commit_tracking()

    def test_moving_one_order_to_an_open_month(self):
        first, second = self._two_orders()
        self._move(first, self.month_b)
        self.assertEqual(self._totals(), (30, 100, 0))
        self._again(first, second)
        self.assertEqual(self._totals(), (30, 100, 0))

    def test_billing_one_order_due_in_an_open_month(self):
        first, second = self._two_orders()
        bill = self._bill_due(first, self.month_b, post=False)
        self.assertEqual(self._totals(), (30, 100, 0))
        bill.action_post()
        self._commit_tracking()
        self._again(first, second)
        self.assertEqual(self._totals(), (30, 100, 0))

    def test_moving_one_order_to_a_month_without_plan(self):
        first, second = self._two_orders()
        self._move(first, self.month_none)
        self.assertEqual(self._totals(), (30, 0, 0))
        self.assertEqual(self._reserved(self.pr), [(self.month_a, 30)])
        self._again(first, second)
        self.assertEqual(self._totals(), (30, 0, 0))

    def test_order_billed_in_the_closed_month_stays_on_record(self):
        first, second = self._two_orders()
        bill = self._bill_due(first, self.month_a)
        self.assertFalse(self._commitments(bill))
        self.assertEqual(self._totals(), (130, 0, 0))
        self._again(first, second)
        self.assertEqual(self._totals(), (130, 0, 0))
        self._move(first, self.month_b)
        self.assertEqual(self._totals(), (130, 0, 0))

    def test_order_billed_in_the_closed_month_then_the_other_cancelled(self):
        first, second = self._two_orders()
        self._bill_due(first, self.month_a)
        second.button_cancel()
        self._commit_tracking()
        self.assertEqual(self._totals(), (100, 0, 0))

    def test_order_billed_in_the_closed_month_then_requisition_cancelled(self):
        first, second = self._two_orders()
        self._bill_due(first, self.month_a)
        self.pr.action_cancel_requisition()
        self._commit_tracking()
        self.assertEqual(self._totals(), (130, 0, 0))

    def test_order_billed_in_the_closed_month_then_the_other_moved(self):
        first, second = self._two_orders()
        self._bill_due(first, self.month_a)
        self._move(second, self.month_b)
        self.assertEqual(self._totals(), (100, 30, 0))

    def test_every_order_billed_in_the_closed_month_then_moved_away(self):
        first, second = self._two_orders()
        self._bill_due(first, self.month_a)
        self._bill_due(second, self.month_a)
        self._move(first, self.month_none)
        self.assertEqual(self._totals(), (130, 0, 0))

    def test_bill_reserved_before_closing_is_counted_once(self):
        first, second = self._two_orders(close=False)
        bill = self._bill_due(first, self.month_a, post=False)
        self._close()
        bill.action_post()
        self._commit_tracking()
        self.assertEqual(self._totals(), (130, 0, 0))
        self.assertEqual(self._amount(self.pr), 30)

    def test_moving_one_order_to_another_closed_month_keeps_the_record(self):
        first, second = self._two_orders()
        self.plan_b.write({'state': 'closed'})
        self._move(first, self.month_b)
        self.assertEqual(self._totals(), (130, 0, 0))
        self._again(first, second)
        self.assertEqual(self._totals(), (130, 0, 0))

    def test_amounts_merged_into_one_closed_month_by_older_code_stay(self):
        first = self._order_in(self.month_a, 30)
        second = self._order_in(self.month_b, 100)
        self._confirm(first)
        self._confirm(second)
        records = self._commitments(self.pr).sorted('date')
        records[1].sudo().action_release()
        records[0].sudo().write({'amount': 130})
        self.plan_a.write({'state': 'closed'})
        self.plan_b.write({'state': 'closed'})
        self._commit_tracking()
        self._again(first, second)
        self.assertEqual(self._totals(), (130, 0, 0))

    def test_receipts_the_budget_never_books_stay_on_record(self):
        first, second = self._two_orders(close=False)
        receipt = self.env['account.move'].create({
            'move_type': 'in_receipt', 'partner_id': self.partner.id,
            'invoice_date': self.month_a, 'invoice_date_due': self.month_a,
            'invoice_line_ids': [(0, 0, {
                'product_id': self.product.id, 'quantity': 1, 'price_unit': 100,
                'tax_ids': [(5, 0, 0)], 'purchase_line_id': first.order_line.id,
                'analytic_distribution': {str(self.analytic_account.id): 100}})]})
        receipt.action_post()
        self._commit_tracking()
        self.assertFalse(self._commitments(receipt))
        # as left by older code: one reservation still showing the whole amount
        self.pr.sudo()._get_linked_confirmed_pos()[:1]._consume_monthly_analytic_budget()
        self._commitments(self.pr).sudo().write({'amount': 130})
        self._close()
        self._again(first, second)
        self.assertEqual(self._totals(), (130, 0, 0))

    def test_a_bill_netting_to_zero_keeps_the_record(self):
        first, second = self._two_orders()
        line = {
            'product_id': self.product.id, 'quantity': 1, 'tax_ids': [(5, 0, 0)],
            'analytic_distribution': {str(self.analytic_account.id): 100}}
        bill = self.env['account.move'].create({
            'move_type': 'in_invoice', 'partner_id': self.partner.id,
            'invoice_date': self.month_a, 'invoice_date_due': self.month_a,
            'invoice_line_ids': [
                (0, 0, dict(line, price_unit=100, purchase_line_id=first.order_line.id)),
                (0, 0, dict(line, price_unit=-100))]})
        bill.action_post()
        self._commit_tracking()
        self._again(first, second)
        self.assertEqual(self._totals(), (130, 0, 0))

    def test_closed_record_above_what_was_spent_is_trimmed_once(self):
        first, second = self._two_orders(close=False)
        self._bill_due(first, self.month_a)
        self._commitments(self.pr).sudo().write({'amount': 500})
        self._close()
        for _turn in range(3):
            self._again(first, second)
            self.assertEqual(self._totals(), (130, 0, 0))

    def _three_orders_two_closed_months(self):
        """Orders of 100 and 30 in month A and of 50 in month B, both closed."""
        first = self._order_in(self.month_a, 100)
        second = self._order_in(self.month_a, 30)
        third = self._order_in(self.month_b, 50)
        for order in (first, second, third):
            self._confirm(order)
        self.plan_a.write({'state': 'closed'})
        self.plan_b.write({'state': 'closed'})
        self._commit_tracking()
        self.assertEqual(self._totals(), (130, 50, 0))
        return first, second, third

    def _assert_nothing_lost(self, *orders):
        self.assertEqual(sum(self._totals()), 180)
        self._again(*orders)
        self.assertEqual(sum(self._totals()), 180)

    def test_moving_between_two_closed_months_that_hold_amounts(self):
        orders = self._three_orders_two_closed_months()
        self._move(orders[0], self.month_b)
        self._assert_nothing_lost(*orders)

    def test_bill_moved_into_a_closed_month_that_holds_an_amount(self):
        orders = self._three_orders_two_closed_months()
        bill = self._bill_due(orders[0], self.month_a)
        self._assert_nothing_lost(*orders)
        bill.write({'invoice_date_due': self.month_b})
        self._commit_tracking()
        self._assert_nothing_lost(*orders)

    def test_billed_due_in_a_closed_month_that_holds_an_amount(self):
        orders = self._three_orders_two_closed_months()
        self._bill_due(orders[0], self.month_b)
        self._assert_nothing_lost(*orders)

    def test_requisition_cancelled_after_such_a_bill(self):
        orders = self._three_orders_two_closed_months()
        self._bill_due(orders[0], self.month_b)
        self.pr.action_cancel_requisition()
        self._commit_tracking()
        self.assertEqual(sum(self._totals()), 180)

    def test_bill_of_two_requisitions_that_books_less_than_billed(self):
        other = self._create_pr(target=self.month_a, state='waiting_purchase_approval', lines=[
            (0, 0, {'product_id': self.product.id, 'quantity': 1, 'unit_price': 30,
                    'analytic_distribution': {str(self.analytic_account.id): 100}})])
        self._commit_tracking()
        first = self._order_in(self.month_a, 100)
        second = self._po(self.month_a, price=30, pr_name=other.name)
        self._confirm(first)
        self._confirm(second)
        self.assertEqual(self._totals(), (130, 0, 0))
        self.plan_a.write({'state': 'closed'})
        self._commit_tracking()
        bill = self.env['account.move'].create({
            'move_type': 'in_invoice', 'partner_id': self.partner.id,
            'invoice_date': self.month_a, 'invoice_date_due': self.month_a,
            'invoice_line_ids': [(0, 0, {
                'product_id': self.product.id, 'quantity': 1,
                'price_unit': order.order_line.price_unit, 'tax_ids': [(5, 0, 0)],
                'purchase_line_id': order.order_line.id,
                'analytic_distribution': {str(self.analytic_account.id): 100}})
                for order in (first, second)]})
        bill.action_post()
        self._commit_tracking()
        self.assertEqual(self._totals(), (130, 0, 0))
        # as left behind by older code: the bill books 100 of the 130 it spends
        record = self.env['budget.commitment'].sudo().create({
            'budget_source': 'monthly', 'document_model': 'account.move',
            'document_id': bill.id, 'amount': 100, 'state': 'used',
            'date': self.month_a, 'company_id': self.env.company.id,
            'analytic_account_id': self.analytic_account.id})
        for _turn in range(2):
            self._again(first, second)
            self.assertEqual(record.amount, 100)
            self.assertAlmostEqual(
                self._amount(self.pr) + self._amount(other), 30, places=1)
            self.assertAlmostEqual(self._totals()[0], 130, places=1)

    def test_moving_the_requisition_to_an_open_month(self):
        self._two_orders()
        self._move(self.pr, self.month_b)
        self.assertEqual(self._totals(), (0, 130, 0))

    def test_direct_order_billed_before_closing_is_counted_once(self):
        po = self._po(self.month_a, price=100)
        po.write({'order_line': [(1, po.order_line.id, {'product_qty': 2})]})
        self._commit_tracking()
        self._confirm(po)
        before = self._total(self.plan_a)
        bill = self._bill_due(po, self.month_a, post=False)
        self._close()
        bill.action_post()
        self._commit_tracking()
        self.assertEqual(self._total(self.plan_a), before)


class TestWarningsForOrdersInDifferentMonths(SplitMonthCase):

    def test_ribbons(self):
        first, second = self._two_months()
        self.assertEqual(
            (first.monthly_budget_ribbon, second.monthly_budget_ribbon,
             self.pr.monthly_budget_ribbon),
            ('reserved_ok', 'reserved_ok', 'reserved_ok'))

    def test_requisition_ribbon_when_one_month_cannot_be_booked(self):
        first, second = self._two_months()
        self._move(second, self.month_none)
        self.pr.invalidate_recordset(['monthly_budget_ribbon'])
        second.invalidate_recordset(['monthly_budget_ribbon'])
        self.assertEqual(second.monthly_budget_ribbon, 'not_reserved')
        self.assertEqual(self.pr.monthly_budget_ribbon, 'not_reserved')

    def test_preview_counts_only_the_amount_of_the_moved_order(self):
        first, second = self._two_months()
        message = self.env['monthly.budget.impact']._preview_warning(
            second, self.month_c)['warning']['message']
        self.assertIn('ยอดจองที่เกี่ยวข้อง 70.00', message)
        message = self.env['monthly.budget.impact']._preview_warning(
            second, self.month_a)['warning']['message']
        self.assertIn('ยอดจองที่เกี่ยวข้อง 70.00', message)

    def test_preview_when_two_orders_share_a_month(self):
        first, second = self._two_months()
        self._move(second, self.month_a)
        message = self.env['monthly.budget.impact']._preview_warning(
            second, self.month_c)['warning']['message']
        self.assertIn('ยอดจองที่เกี่ยวข้อง 70.00', message)
