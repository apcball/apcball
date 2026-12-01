# -*- coding: utf-8 -*-
from dateutil.relativedelta import relativedelta

from odoo import fields
from odoo.tests.common import Form, TransactionCase
from odoo.tools import format_date

from .common import BudgetTestMixin


class PaymentHistoryCase(TransactionCase, BudgetTestMixin):
    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        cls._setup_budget_test_data()
        # Far-future months so that plans already in the database do not interfere.
        cls.month_a = fields.Date.to_date('2031-03-10')
        cls.month_b = cls.month_a + relativedelta(months=1)
        cls.month_none = cls.month_a + relativedelta(months=6)

    def setUp(self):
        super().setUp()
        self.plan_a = self._create_confirmed_plan(self.month_a, budget_amount=1000)
        self.plan_b = self._create_confirmed_plan(self.month_b, budget_amount=1000)

    # ── helpers ──────────────────────────────────────────────────
    def _commit_tracking(self):
        """Run what a database commit would run: recompute, then tracking notes."""
        self.env.flush_all()
        self.env.cr.precommit.run()
        self.env.flush_all()
        self.env.invalidate_all()

    def _messages(self, record):
        return self.env['mail.message'].sudo().search(
            [('model', '=', record._name), ('res_id', '=', record.id)], order='id')

    def _new_messages(self, record, before):
        return self._messages(record) - before

    def _date_values(self, messages, field_name):
        values = messages.sudo().tracking_value_ids.filtered(
            lambda v: v.field_id.name == field_name)
        return [(
            v.old_value_datetime and v.old_value_datetime.date(),
            v.new_value_datetime and v.new_value_datetime.date(),
        ) for v in values]

    def _commitments(self, record):
        return self.env['budget.commitment'].sudo().search([
            ('document_model', '=', record._name), ('document_id', '=', record.id),
            ('budget_source', '=', 'monthly'), ('state', 'in', ('reserved', 'used'))])

    def _po(self, target, price=100, pr_name=False):
        po = self._create_po(target=target, pr_name=pr_name, lines=[(0, 0, {
            'product_id': self.product.id, 'product_qty': 1, 'price_unit': price,
            'taxes_id': [(5, 0, 0)],
            'analytic_distribution': {str(self.analytic_account.id): 100},
        })])
        self._commit_tracking()
        return po

    def _bill(self, po=False, due=None, move_type='in_invoice'):
        line = {
            'product_id': self.product.id, 'quantity': 1, 'price_unit': 100,
            'tax_ids': [(5, 0, 0)],
            'analytic_distribution': {str(self.analytic_account.id): 100},
        }
        if po:
            line['purchase_line_id'] = po.order_line[0].id
        vals = {
            'move_type': move_type, 'partner_id': self.partner.id,
            'invoice_date': self.month_a, 'invoice_line_ids': [(0, 0, line)],
        }
        if due:
            vals['invoice_date_due'] = due
        bill = self.env['account.move'].create(vals)
        self._commit_tracking()
        return bill

    def _move(self, record, date):
        record.write({'payment_date': date, 'payment_date_manual': date})
        self._commit_tracking()


class TestPaymentHistory(PaymentHistoryCase):

    def test_po_change_logs_old_new_and_author_once(self):
        po = self._po(self.month_a)
        user = self.env.ref('base.user_admin')
        before = self._messages(po)
        new_date = self.month_a + relativedelta(days=3)
        self._move(po.with_user(user), new_date)
        messages = self._new_messages(po, before)
        self.assertEqual(len(messages), 1)
        self.assertEqual(self._date_values(messages, 'payment_date'), [(self.month_a, new_date)])
        self.assertEqual(
            self._date_values(messages, 'payment_date_manual'), [(self.month_a, new_date)])
        self.assertEqual(messages.author_id, user.partner_id)
        self.assertEqual(messages.subtype_id, self.env.ref('mail.mt_note'))

    def test_same_value_write_logs_nothing(self):
        po = self._po(self.month_a)
        before = self._messages(po)
        self._move(po, self.month_a)
        self.assertFalse(self._new_messages(po, before))

    def test_no_notification_or_email_to_followers(self):
        po = self._po(self.month_a)
        follower = self.env['res.partner'].create(
            {'name': 'Follower', 'email': 'follower@example.com'})
        po.message_subscribe(partner_ids=follower.ids)
        self._commit_tracking()
        counts = lambda: (self.env['mail.mail'].sudo().search_count([]),
                          self.env['mail.notification'].sudo().search_count([]))
        before = counts()
        self._move(po, self.month_b)
        self.assertEqual(counts(), before)

    def test_manual_value_at_creation_is_visible(self):
        po = self.env['purchase.order'].create({
            'partner_id': self.partner.id, 'payment_date': self.month_b})
        bodies = ' '.join(self._messages(po).mapped('body'))
        self.assertIn('กำหนดเองตั้งแต่สร้างเอกสาร', bodies)
        self.assertIn(format_date(self.env, self.month_b), bodies)
        auto = self.env['purchase.order'].create({'partner_id': self.partner.id})
        self.assertNotIn('ตั้งแต่สร้าง', ' '.join(self._messages(auto).mapped('body')))

    def test_requisition_creation_and_change(self):
        pr = self._create_pr()
        pr.payment_date_manual = False
        self._commit_tracking()
        before = self._messages(pr)
        self._move(pr, self.month_b)
        messages = self._new_messages(pr, before)
        self.assertEqual(len(messages), 1)
        self.assertEqual(self._date_values(messages, 'payment_date')[0][1], self.month_b)

    def test_compute_from_order_date_is_logged(self):
        po = self.env['purchase.order'].create({
            'partner_id': self.partner.id, 'date_order': '2031-01-01 05:00:00'})
        self._commit_tracking()
        old = po.payment_date
        before = self._messages(po)
        po.write({'date_order': '2031-01-11 05:00:00'})
        self._commit_tracking()
        messages = self._new_messages(po, before)
        self.assertEqual(
            self._date_values(messages, 'payment_date'),
            [(old, old + relativedelta(days=10))])
        self.assertIn('คำนวณอัตโนมัติ', ' '.join(messages.mapped('body')))

    def test_multi_record_write(self):
        orders = self._po(self.month_a) | self._po(self.month_a)
        before = {po.id: self._messages(po) for po in orders}
        self._move(orders, self.month_b)
        for po in orders:
            messages = self._new_messages(po, before[po.id])
            self.assertEqual(
                self._date_values(messages, 'payment_date'), [(self.month_a, self.month_b)])
            self.assertEqual(self._commitments(po).mapped('date'), [self.month_b])

    def test_sync_from_requisition_states_source(self):
        pr = self._create_pr(target=self.month_a)
        po = self._po(self.month_a, pr_name=pr.name)
        self._commit_tracking()
        before = self._messages(po)
        self._move(pr, self.month_b)
        messages = self._new_messages(po, before).filtered('tracking_value_ids')
        self.assertEqual(len(messages), 1)
        self.assertIn('ซิงก์จากใบขอซื้อ %s' % pr.name, messages.body)

    def test_sync_from_bill_reaches_po_and_requisition(self):
        pr = self._create_pr(target=self.month_a, state='waiting_purchase_approval')
        po = self._po(self.month_a, pr_name=pr.name)
        bill = self._bill(po=po, due=self.month_a)
        before = {rec: self._messages(rec) for rec in (po, pr, bill)}
        bill.write({'invoice_date_due': self.month_b})
        self._commit_tracking()
        for record in (po, pr):
            messages = self._new_messages(record, before[record]).filtered('tracking_value_ids')
            self.assertEqual(len(messages), 1, record._name)
            self.assertIn('วันครบกำหนดของบิลผู้ขาย', messages.body)
        own = self._new_messages(bill, before[bill]).filtered('tracking_value_ids')
        self.assertEqual(
            self._date_values(own, 'invoice_date_due'), [(self.month_a, self.month_b)])

    def test_draft_bill_following_po_is_logged(self):
        po = self._po(self.month_a)
        bill = self._bill(po=po, due=self.month_a)
        # The module only lets the PO drive due dates it filled in itself.
        bill.with_context(skip_monthly_bill_budget_sync=True).write(
            {'monthly_bill_due_date_from_po': True})
        self._commit_tracking()
        before = self._messages(bill)
        self._move(po, self.month_b)
        messages = self._new_messages(bill, before).filtered('tracking_value_ids')
        self.assertEqual(
            self._date_values(messages, 'invoice_date_due'), [(self.month_a, self.month_b)])
        self.assertIn(po.name, messages.body)

    def test_customer_invoice_due_date_not_tracked(self):
        invoice = self._bill(move_type='out_invoice', due=self.month_a)
        before = self._messages(invoice)
        invoice.write({'invoice_date_due': self.month_b})
        self._commit_tracking()
        self.assertFalse(self._date_values(
            self._new_messages(invoice, before), 'invoice_date_due'))

    def test_commitment_date_history(self):
        po = self._po(self.month_a)
        commitment = self._commitments(po)
        before = self._messages(commitment)
        self._move(po, self.month_b)
        self.assertEqual(
            self._date_values(self._new_messages(commitment, before), 'date'),
            [(self.month_a, self.month_b)])


class TestBudgetImpact(PaymentHistoryCase):

    def _warning(self, record, date, field_name='payment_date'):
        return self.env['monthly.budget.impact']._preview_warning(
            record.new({field_name: date}, origin=record), date)

    def test_warning_move_within_budget(self):
        po = self._po(self.month_a)
        message = self._warning(po, self.month_b)['warning']['message']
        self.assertIn('03/2031 → 04/2031', message)
        self.assertIn(self.analytic_account.display_name, message)
        self.assertIn('100.00', message)
        self.assertIn('900.00', message)
        self.assertNotIn('Request Budget Approval', message)

    def test_warning_over_budget_blocks_direct_po(self):
        self._po(self.month_b, price=950)
        po = self._po(self.month_a)
        message = self._warning(po, self.month_b)['warning']['message']
        self.assertIn('เกินงบ 50.00', message)
        self.assertIn('Request Budget Approval', message)

    def test_warning_over_budget_on_po_to_approve_does_not_claim_a_block(self):
        self._po(self.month_b, price=950)
        po = self._po(self.month_a)
        po.write({'state': 'to approve'})
        self._commit_tracking()
        message = self._warning(po, self.month_b)['warning']['message']
        self.assertIn('เกินงบ 50.00', message)
        self.assertIn('ระบบไม่บล็อกเอกสารในขั้นปัจจุบัน', message)
        self.assertNotIn('จะส่งตรวจ/อนุมัติไม่ได้', message)

    def test_warning_month_without_plan(self):
        po = self._po(self.month_a)
        message = self._warning(po, self.month_none)['warning']['message']
        self.assertIn('ไม่มีแผนงบ', message)
        self.assertIn('ไม่พบแผนงบของเดือนใหม่', message)
        self.assertNotIn('Request Budget Approval', message)

    def test_no_warning_same_month_or_without_reservation(self):
        po = self._po(self.month_a)
        self.assertIsNone(self._warning(po, self.month_a + relativedelta(days=2)))
        empty = self.env['purchase.order'].create({'partner_id': self.partner.id})
        self.assertIsNone(self._warning(empty, self.month_b))

    def test_form_warns_before_saving_and_changes_nothing(self):
        po = self._po(self.month_a)
        before = self._commitments(po).mapped('date')
        with self.assertLogs('odoo.tests', level='WARNING') as logs:
            form = Form(po)
            form.payment_date = self.month_b
        self.assertIn('ย้ายวันจ่าย', ' '.join(logs.output))
        self.assertEqual(self._commitments(po).mapped('date'), before)
        self.assertEqual(po.payment_date, self.month_a)
        form.save()
        self.assertEqual(po.payment_date, self.month_b)

    def test_requisition_warning_lists_linked_documents(self):
        pr = self._create_pr(target=self.month_a, state='waiting_purchase_approval')
        po = self._po(self.month_a, pr_name=pr.name)
        message = self._warning(pr, self.month_b)['warning']['message']
        self.assertIn(po.name, message)

    def test_bill_warning(self):
        bill = self._bill(due=self.month_a)
        message = self._warning(bill, self.month_b, 'invoice_date_due')['warning']['message']
        self.assertIn('03/2031 → 04/2031', message)

    def test_result_note_after_saving(self):
        self._po(self.month_b, price=950)
        po = self._po(self.month_a)
        before = self._messages(po)
        self._move(po, self.month_b)
        notes = self._new_messages(po, before).filtered(lambda m: 'ผลกระทบงบ' in m.body)
        self.assertEqual(len(notes), 1)
        self.assertIn('เกินงบ 50.00', notes.body)
        self.assertIn('Request Budget Approval', notes.body)
        self.assertEqual(notes.subtype_id, self.env.ref('mail.mt_note'))

    def test_result_note_only_on_edited_document(self):
        pr = self._create_pr(target=self.month_a, state='waiting_purchase_approval')
        po = self._po(self.month_a, pr_name=pr.name)
        self._commit_tracking()
        before = {rec: self._messages(rec) for rec in (pr, po)}
        self._move(pr, self.month_b)
        count = lambda rec: len(self._new_messages(rec, before[rec]).filtered(
            lambda m: 'ผลกระทบงบ' in m.body))
        self.assertEqual((count(pr), count(po)), (1, 0))

    def test_result_note_reports_released_reservation(self):
        po = self._po(self.month_a)
        before = self._messages(po)
        self._move(po, self.month_none)
        body = ' '.join(self._new_messages(po, before).mapped('body'))
        self.assertIn('ปล่อยยอดจองเดือนเดิมแล้ว', body)
        self.assertFalse(self._commitments(po))

    def test_ribbon_follows_saved_state(self):
        po = self._po(self.month_a)
        self.assertEqual(po.monthly_budget_ribbon, 'reserved_ok')
        self._po(self.month_b, price=950)
        self._move(po, self.month_b)
        self.assertEqual(po.monthly_budget_ribbon, 'reserved_over')
        self._move(po, self.month_none)
        self.assertEqual(po.monthly_budget_ribbon, 'not_reserved')
        po.button_cancel()
        self._commit_tracking()
        self.assertEqual(po.monthly_budget_ribbon, 'cancel')

    def test_ribbon_requisition(self):
        pr = self._create_pr(target=self.month_a)
        self.assertEqual(pr.monthly_budget_ribbon, 'not_reserved')
        pr.write({'state': 'waiting_purchase_approval'})
        self._commit_tracking()
        self.assertEqual(pr.monthly_budget_ribbon, 'reserved_ok')

    def test_purchase_user_without_budget_rights(self):
        po = self._po(self.month_a)
        user = self.env['res.users'].create({
            'name': 'Plain Buyer', 'login': 'plain_buyer_payment_history',
            'email': 'buyer@example.com',
            'groups_id': [(6, 0, [self.env.ref('base.group_user').id,
                                  self.env.ref('purchase.group_purchase_user').id])],
        })
        self.env.invalidate_all()
        as_user = po.with_user(user)
        self.assertEqual(as_user.monthly_budget_ribbon, 'reserved_ok')
        self.assertIn('warning', self._warning(as_user, self.month_b))
        # Saving a new date already needs a monthly budget group (existing rule of
        # the reservation code), so grant it for the write.
        user.write({'groups_id': [(4, self.env.ref(
            'biz_monthly_analytic_budget.group_monthly_budget_user').id)]})
        self._move(po.with_user(user), self.month_b)
        self.assertEqual(po.payment_date, self.month_b)

    def test_history_does_not_change_budget_figures(self):
        po = self._po(self.month_a)
        self._move(po, self.month_b)
        line_a, line_b = self.plan_a.budget_line_ids, self.plan_b.budget_line_ids
        self.env.invalidate_all()
        self.assertEqual((line_a.reserved_amount, line_b.reserved_amount), (0.0, 100.0))
        self.assertEqual(len(self._commitments(po)), 1)
