# -*- coding: utf-8 -*-
"""Reservation and budget check rules around a moving expected payment date."""
from dateutil.relativedelta import relativedelta

from odoo import fields
from odoo.exceptions import UserError
from odoo.tests.common import Form

from .test_payment_history import PaymentHistoryCase

ORDER_DATE_A = '2031-02-08 05:00:00'   # + 30 days = 10/03/2031 (month A)
ORDER_DATE_B = '2031-03-11 05:00:00'   # + 30 days = 10/04/2031 (month B)


class BudgetFixCase(PaymentHistoryCase):

    def _lines(self, price=100):
        return [(0, 0, {
            'product_id': self.product.id, 'product_qty': 1, 'price_unit': price,
            'taxes_id': [(5, 0, 0)],
            'analytic_distribution': {str(self.analytic_account.id): 100},
        })]

    def _auto_po(self, order_date=ORDER_DATE_A, price=100, **extra):
        po = self.env['purchase.order'].create(dict(
            partner_id=self.partner.id, date_order=order_date,
            order_line=self._lines(price), **extra))
        self._commit_tracking()
        return po

    def _reserved(self, record):
        return sorted((c.date, c.amount) for c in self._commitments(record)
                      if c.state == 'reserved')

    def _approve(self, document, plan):
        field = 'ref_po_id' if document._name == 'purchase.order' else 'ref_pr_id'
        request = self.env['buz.monthly.budget.approval.request'].create({
            'document_type': 'po' if field == 'ref_po_id' else 'pr',
            field: document.id, 'plan_id': plan.id, 'amount_overage': 50})
        request.write({'state': 'approved'})
        self._commit_tracking()
        return request


class TestReleaseWithoutPlan(BudgetFixCase):

    def test_order_moved_to_month_without_plan(self):
        po = self._po(self.month_a)
        self._move(po, self.month_none)
        self.assertFalse(self._reserved(po))
        self.assertEqual(po.monthly_budget_ribbon, 'not_reserved')
        with self.assertRaises(UserError):
            po._check_monthly_analytic_budget_limit()

    def test_requisition_and_its_order_moved_to_month_without_plan(self):
        pr = self._create_pr(target=self.month_a, state='waiting_purchase_approval')
        po = self._po(self.month_a, pr_name=pr.name)
        self._move(pr, self.month_none)
        self.assertEqual(po.payment_date, self.month_none)
        self.assertFalse(self._reserved(pr))
        self.assertFalse(self._reserved(po))
        with self.assertRaises(UserError):
            pr._check_monthly_analytic_budget()
        with self.assertRaises(UserError):
            po._check_monthly_analytic_budget_limit()

    def test_draft_bill_moved_to_month_without_plan(self):
        bill = self._bill(due=self.month_a)
        self.assertTrue(self._reserved(bill))
        bill.write({'invoice_date_due': self.month_none})
        self._commit_tracking()
        self.assertFalse(self._reserved(bill))

    def test_month_with_plan_but_no_budget_line(self):
        other = self.env['monthly.budget.plan'].create({
            'month': str(self.month_none.month), 'year': str(self.month_none.year),
            'company_id': self.env.company.id, 'total_budget': 1000})
        self.env['monthly.budget.line'].create({
            'plan_id': other.id, 'analytic_account_id': self.analytic_account_2.id,
            'percentage': 100.0})
        other.action_confirm()
        po = self._po(self.month_a)
        self._move(po, self.month_none)
        self.assertFalse(self._reserved(po))

    def test_confirming_the_plan_later_reserves_again(self):
        po = self._po(self.month_a)
        self._move(po, self.month_none)
        self._create_confirmed_plan(self.month_none, budget_amount=1000)
        self._commit_tracking()
        self.assertEqual(self._reserved(po), [(self.month_none, 100.0)])

    def test_old_data_is_left_alone_until_the_date_moves(self):
        po = self._po(self.month_a)
        # A reservation stranded by the previous code.
        po.with_context(monthly_budget_move_root=True, monthly_budget_impact_root=True).write(
            {'payment_date': self.month_none, 'payment_date_manual': self.month_none})
        self._commit_tracking()
        self.assertEqual(self._reserved(po), [(self.month_a, 100.0)])
        po.write({'order_line': [(1, po.order_line.id, {'name': 'edited'})]})
        po.write({'payment_date': self.month_none + relativedelta(days=1)})
        self._commit_tracking()
        self.assertEqual(self._reserved(po), [(self.month_a, 100.0)])

    def test_requisition_reservation_kept_while_another_order_uses_it(self):
        pr = self._create_pr(target=self.month_a, state='waiting_purchase_approval')
        first = self._po(self.month_a, pr_name=pr.name)
        self._po(self.month_a, pr_name=pr.name)
        self._move(first, self.month_none)
        self.assertTrue(self._reserved(pr))


class TestChecksFollowTheMonth(BudgetFixCase):

    def _strand(self, record, date):
        self._commitments(record).write({'date': date})
        self._commit_tracking()

    def test_reservation_in_another_month_is_not_counted(self):
        self._po(self.month_b, price=950)
        po = self._po(self.month_b, price=100)
        self._strand(po, self.month_a)
        self.assertFalse(po._is_counted_in_monthly_budget_reserve(self.plan_b))
        with self.assertRaises(UserError):
            po._check_monthly_analytic_budget_limit()

    def test_requisition_check_ignores_other_month(self):
        self._po(self.month_b, price=950)
        pr = self._create_pr(target=self.month_b, state='waiting_purchase_approval')
        self._strand(pr, self.month_a)
        with self.assertRaises(UserError):
            pr._check_monthly_analytic_budget()

    def test_covered_requisition_still_skips_the_check(self):
        pr = self._create_pr(target=self.month_a, state='waiting_purchase_approval')
        po = self._po(self.month_a, price=100, pr_name=pr.name)
        self._po(self.month_a, price=1000)       # month A is now over budget
        self.assertTrue(po._pr_covers_budget(self.plan_a, self.analytic_account.id))
        po._check_monthly_analytic_budget_limit()

    def test_requisition_reserved_in_another_month_does_not_skip(self):
        pr = self._create_pr(target=self.month_a, state='waiting_purchase_approval')
        po = self._po(self.month_a, price=100, pr_name=pr.name)
        self._po(self.month_b, price=950)
        po.with_context(monthly_budget_move_root=True, skip_expected_payment_sync=True).write(
            {'payment_date': self.month_b, 'payment_date_manual': self.month_b})
        self._commitments(po).action_release()
        self._commit_tracking()
        self.assertFalse(po._pr_covers_budget(self.plan_b, self.analytic_account.id))
        with self.assertRaises(UserError):
            po._check_monthly_analytic_budget_limit()


class TestApprovalMonth(BudgetFixCase):

    def test_order_approval_only_counts_in_its_month(self):
        self._po(self.month_a, price=1000)
        self._po(self.month_b, price=1000)
        po = self._po(self.month_a, price=100)
        request = self._approve(po, self.plan_a)
        self.assertEqual(request.approved_plan_ids, self.plan_a)
        po._check_monthly_analytic_budget_limit()
        self.assertTrue(po.buz_budget_approval_valid)
        self.assertEqual(po.monthly_budget_ribbon, 'approved')
        self._move(po, self.month_b)
        self.assertEqual(request.plan_id, self.plan_a)
        self.assertFalse(po.buz_budget_approval_valid)
        self.assertEqual(po.monthly_budget_ribbon, 'reserved_over')
        with self.assertRaises(UserError):
            po._check_monthly_analytic_budget_limit()
        self._move(po, self.month_a)
        po._check_monthly_analytic_budget_limit()

    def test_requisition_approval_only_counts_in_its_month(self):
        self._po(self.month_b, price=1000)
        pr = self._create_pr(target=self.month_a)
        self._approve(pr, self.plan_a)
        pr._check_monthly_analytic_budget()
        self._move(pr, self.month_b)
        self.assertFalse(pr.buz_budget_approval_valid)
        with self.assertRaises(UserError):
            pr._check_monthly_analytic_budget()

    def test_request_approved_before_the_fix_uses_its_plan_month(self):
        po = self._po(self.month_a)
        request = self._approve(po, self.plan_a)
        request.approved_plan_ids = [(5, 0, 0)]
        self.assertTrue(request._covers_document(po))
        self.assertFalse(request._covers_document(po, self.month_b))
        request.plan_id = False
        self.assertTrue(request._covers_document(po, self.month_b))

    def test_warning_mentions_block_when_approval_does_not_follow(self):
        self._po(self.month_b, price=1000)
        po = self._po(self.month_a)
        self._approve(po, self.plan_a)
        message = self.env['monthly.budget.impact']._preview_warning(
            po.new({'payment_date': self.month_b}, origin=po),
            self.month_b)['warning']['message']
        self.assertIn('Request Budget Approval', message)


class TestRecomputedDates(BudgetFixCase):

    def test_order_date_written_by_api_moves_the_reservation(self):
        po = self._auto_po()
        self.assertEqual(self._reserved(po), [(self.month_a, 100.0)])
        po.write({'date_order': ORDER_DATE_B})
        self._commit_tracking()
        self.assertEqual(po.payment_date, self.month_b)
        self.assertFalse(po.payment_date_manual)
        self.assertEqual(self._reserved(po), [(self.month_b, 100.0)])

    def test_locked_date_does_not_move(self):
        po = self._po(self.month_a)
        po.write({'date_order': ORDER_DATE_B})
        self._commit_tracking()
        self.assertEqual(self._reserved(po), [(self.month_a, 100.0)])

    def test_requisition_request_date_moves_reservation_and_order(self):
        pr = self._create_pr()
        pr.write({'request_date': '2031-02-08'})
        pr.write({'state': 'waiting_purchase_approval'})
        po = self._auto_po(requisition_order=pr.name)
        self.assertEqual(self._reserved(pr), [(self.month_a, 100.0)])
        pr.write({'request_date': '2031-03-11'})
        self._commit_tracking()
        self.assertEqual(pr.payment_date, self.month_b)
        self.assertEqual(po.payment_date, self.month_b)
        self.assertEqual(self._reserved(pr), [(self.month_b, 100.0)])

    def test_requisition_line_vendor_written_directly(self):
        term = self.env['account.payment.term'].create({
            'name': 'fix 60d', 'line_ids': [(0, 0, {
                'value': 'percent', 'value_amount': 100, 'nb_days': 60})]})
        vendor = self.env['res.partner'].create(
            {'name': 'Vendor 60d', 'property_supplier_payment_term_id': term.id})
        pr = self._create_pr()
        pr.write({'vendor_id': False, 'request_date': '2031-02-08'})
        pr.write({'state': 'waiting_purchase_approval'})
        self.assertEqual(self._reserved(pr), [(self.month_a, 100.0)])
        pr.requisition_order_ids.write({'partner_id': vendor.id})
        self._commit_tracking()
        self.assertEqual(pr.payment_date, fields.Date.to_date('2031-04-09'))
        self.assertEqual(self._reserved(pr), [(pr.payment_date, 100.0)])


    def test_buyer_without_budget_rights_can_change_the_order_date(self):
        po = self._auto_po()
        buyer = self.env['res.users'].create({
            'name': 'Buyer No Budget', 'login': 'buyer_no_budget_fix',
            'email': 'buyer2@example.com',
            'groups_id': [(6, 0, [self.env.ref('base.group_user').id,
                                  self.env.ref('purchase.group_purchase_user').id])],
        })
        self.env.invalidate_all()
        po.with_user(buyer).write({'date_order': ORDER_DATE_B})
        self._commit_tracking()
        self.assertEqual(self._reserved(po), [(self.month_b, 100.0)])
        messages = self._messages(po).filtered('tracking_value_ids')
        self.assertEqual(messages[-1].author_id, buyer.partner_id)


class TestNoAccidentalManualDate(BudgetFixCase):

    def test_form_creation_and_edit_stay_automatic(self):
        form = Form(self.env['purchase.order'])
        form.partner_id = self.partner
        with form.order_line.new() as line:
            line.product_id = self.product
        po = form.save()
        self.assertFalse(po.payment_date_manual)
        form = Form(po)
        form.date_order = fields.Datetime.to_datetime(ORDER_DATE_B)
        form.save()
        self.assertEqual(po.payment_date, self.month_b)
        self.assertFalse(po.payment_date_manual)

    def test_a_different_date_is_still_manual(self):
        po = self._auto_po()
        po.write({'payment_date': self.month_b})
        self.assertEqual(po.payment_date_manual, self.month_b)

    def test_duplicates_do_not_copy_the_manual_date(self):
        po = self._po(self.month_b)
        duplicate = po.copy()
        self.assertFalse(duplicate.payment_date_manual)
        self.assertEqual(duplicate.payment_date, duplicate._get_auto_payment_date())
        pr = self._create_pr(target=self.month_b)
        copied = pr.copy()
        self.assertFalse(copied.payment_date_manual)
        self.assertEqual(copied.payment_date, copied._get_auto_payment_date())
