# -*- coding: utf-8 -*-
"""Vendor refunds, cancelled requisitions, and amounts that are allowed to pass."""
from .test_split_requisition import SplitCase


class RefundCase(SplitCase):

    def _vendor_move(self, po, quantity, move_type='in_invoice', post=True, price=None):
        move = self.env['account.move'].create({
            'move_type': move_type, 'partner_id': self.partner.id,
            'invoice_date': self.month_a, 'invoice_date_due': self.month_a,
            'invoice_line_ids': [(0, 0, {
                'product_id': self.product.id, 'quantity': quantity,
                'price_unit': po.order_line.price_unit if price is None else price,
                'tax_ids': [(5, 0, 0)],
                'purchase_line_id': po.order_line.id,
                'analytic_distribution': {str(self.analytic_account.id): 100},
            })],
        })
        if post:
            move.action_post()
        self._commit_tracking()
        return move

    def _two_unit_order(self, pr_name=False):
        po = self._po(self.month_a, price=100, pr_name=pr_name)
        po.write({'order_line': [(1, po.order_line.id, {'product_qty': 2})]})
        self._commit_tracking()
        return po


class TestVendorRefund(RefundCase):
    """Totals include the 200 reserved by the requisition of the set-up."""


    def test_refund_restores_the_unbilled_reservation(self):
        po = self._two_unit_order()
        self._confirm(po)
        self.assertEqual((self._amount(po), self._total(self.plan_a)), (200, 400))
        self._vendor_move(po, 1)
        self.assertEqual((self._amount(po), self._total(self.plan_a)), (100, 400))
        self._vendor_move(po, 1, 'in_refund')
        self.assertEqual((self._amount(po), self._total(self.plan_a)), (200, 400))

    def test_draft_refund_and_its_cancellation(self):
        po = self._two_unit_order()
        self._confirm(po)
        self._vendor_move(po, 2)
        self.assertEqual(self._amount(po), 0)
        refund = self._vendor_move(po, 1, 'in_refund', post=False)
        self.assertEqual((self._amount(po), self._total(self.plan_a)), (100, 400))
        refund.button_cancel()
        self._commit_tracking()
        self.assertEqual((self._amount(po), self._total(self.plan_a)), (0, 400))

    def test_refund_never_reserves_more_than_ordered(self):
        po = self._two_unit_order()
        self._confirm(po)
        self._vendor_move(po, 1, 'in_refund')
        self.assertEqual(self._amount(po), 200)

    def test_refund_on_a_split_requisition(self):
        first = self._two_unit_order(pr_name=self.pr.name)
        second = self._child(price=50)
        self._confirm(first)
        self._vendor_move(first, 1)
        self._vendor_move(first, 1, 'in_refund')
        self.assertEqual((self._amount(self.pr), self._amount(second)), (200, 50))
        self.assertEqual(self._total(self.plan_a), 250)


class TestPriceReductionRefund(RefundCase):
    """A discount refund lowers the spend without making goods billable again.
    Totals include the 200 reserved by the requisition of the set-up."""

    def _order(self):
        po = self._po(self.month_a, price=35)
        po.write({'order_line': [(1, po.order_line.id, {'product_qty': 18})]})
        self._commit_tracking()
        self._confirm(po)
        return po

    def test_discount_after_billing_everything(self):
        po = self._order()                                    # 18 x 35 = 630
        self._vendor_move(po, 18)
        self._vendor_move(po, 18, 'in_refund', price=1)
        self.assertEqual((self._amount(po), self._total(self.plan_a)), (0, 200 + 612))

    def test_discount_after_billing_part(self):
        po = self._order()
        self._vendor_move(po, 10)
        self._vendor_move(po, 10, 'in_refund', price=5)
        self.assertEqual((self._amount(po), self._total(self.plan_a)), (280, 200 + 580))

    def test_discount_without_any_bill(self):
        po = self._order()
        self._vendor_move(po, 1, 'in_refund', price=30)
        self.assertEqual(self._amount(po), 630)

    def test_reversing_a_bill_below_the_order_price_gives_the_quantity_back(self):
        po = self._order()
        self._vendor_move(po, 18, price=30)
        self.assertEqual(self._amount(po), 0)
        self._vendor_move(po, 18, 'in_refund', price=30)
        self.assertEqual((self._amount(po), self._total(self.plan_a)), (630, 200 + 630))

    def test_partial_return_at_full_price(self):
        po = self._order()
        self._vendor_move(po, 18)
        self._vendor_move(po, 3, 'in_refund')
        self.assertEqual((self._amount(po), self._total(self.plan_a)), (105, 200 + 630))

    def test_refund_of_a_negative_line_at_the_ordered_price(self):
        po = self._po(self.month_a, price=-35)
        refund = self._vendor_move(po, -1, 'in_refund', post=False)
        self.assertEqual(
            po._get_budget_billed_qty(po.order_line, refund.invoice_line_ids), 1)

    def test_discount_and_return_together(self):
        po = self._order()
        self._vendor_move(po, 18)
        self._vendor_move(po, 18, 'in_refund', price=1)
        self._vendor_move(po, 2, 'in_refund')
        self.assertEqual(self._amount(po), 70)


class TestCancelRequisition(RefundCase):

    def _split(self):
        first, second = self._child(), self._child()
        self._confirm(first)
        return first, second

    def _assert_still_booked(self, second):
        self._commit_tracking()
        self.assertEqual((self._amount(self.pr), self._amount(second)), (100, 100))
        self.assertEqual(self._total(self.plan_a), 200)

    def test_requester_cancel_keeps_the_confirmed_order(self):
        _first, second = self._split()
        requester = self.pr.user_id
        self.assertFalse(requester.has_group(
            'biz_monthly_analytic_budget.group_monthly_budget_user'))
        self.env.invalidate_all()
        self.pr.with_user(requester).action_cancel_requisition()
        self.assertEqual(self.pr.state, 'draft')
        self._assert_still_booked(second)

    def test_head_and_purchase_cancel_keep_the_confirmed_order(self):
        _first, second = self._split()
        self.pr.action_head_cancel()
        self._assert_still_booked(second)
        self.pr.action_purchase_cancel()
        self._assert_still_booked(second)

    def test_billed_part_is_not_reserved_again(self):
        first, second = self._split()
        self._vendor_move(first, 1)
        self.pr.action_purchase_cancel()
        self._commit_tracking()
        self.assertEqual((self._amount(self.pr), self._amount(second)), (0, 100))
        self.assertEqual(self._total(self.plan_a), 200)

    def test_cancel_without_confirmed_order_releases_as_before(self):
        self.pr.action_purchase_cancel()
        self._commit_tracking()
        self.assertEqual((self._amount(self.pr), self._total(self.plan_a)), (0, 0))


class TestAllowedToPass(RefundCase):
    """Decisions of 30/11/2026: neither case needs a new check."""

    def test_order_above_its_requisition_passes_while_covered(self):
        po = self._child(price=500)          # the requisition asked for 200
        self._po(self.month_a, price=900)    # the month is over budget
        po._check_monthly_analytic_budget_limit()

    def test_amount_raised_after_approval_needs_no_new_request(self):
        self._po(self.month_a, price=1000)
        po = self._po(self.month_a, price=100)
        self._approve(po, self.plan_a)
        po.write({'order_line': [(1, po.order_line.id, {'price_unit': 900})]})
        self._commit_tracking()
        po._check_monthly_analytic_budget_limit()
