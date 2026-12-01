# -*- coding: utf-8 -*-
"""
Change history of the dates that decide the budget month.

History only: nothing here changes how budget is computed, reserved or approved.
Entries are chatter log notes (``_message_log`` / field tracking), which do not
notify or e-mail followers.
"""
from odoo import api, fields, models
from odoo.tools import format_date

from .budget_utils import BILL_TYPES
# Context key carrying "why this date changes" from a sync method to write().
SOURCE_KEY = 'expected_payment_source'


def _format_date(env, value):
    return format_date(env, value) if value else '-'


def _log_sync_source(records, vals, field_names):
    """Attach the sync origin to the tracking note of records whose date really changes."""
    source = records.env.context.get(SOURCE_KEY)
    changed_fields = [name for name in field_names if name in vals]
    if not source or not changed_fields:
        return
    records.filtered(lambda rec: any(
        rec[name] != fields.Date.to_date(vals[name]) for name in changed_fields
    ))._track_set_log_message(source)


def _log_manual_date_at_creation(records):
    for rec in records:
        if not rec.payment_date_manual:
            continue
        # The PO computation returns a datetime for vendors without payment terms.
        auto_date = fields.Date.to_date(rec._get_auto_payment_date())
        if rec.payment_date_manual == auto_date:
            body = (
                'Expected Payment ตอนสร้างเอกสาร: %s (ตรงกับค่าคำนวณอัตโนมัติ '
                'แต่บันทึกเป็นค่ากำหนดเอง จะไม่เปลี่ยนตามวันสั่ง/ผู้ขาย)'
            ) % _format_date(rec.env, rec.payment_date)
        else:
            body = (
                'Expected Payment กำหนดเองตั้งแต่สร้างเอกสาร: %s (ค่าคำนวณอัตโนมัติ: %s)'
            ) % (_format_date(rec.env, rec.payment_date), _format_date(rec.env, auto_date))
        rec._message_log(body=body)


def _default_payment_log_message(record):
    if record.payment_date_manual:
        return 'Expected Payment เป็นค่าที่กำหนดเอง'
    return 'Expected Payment เป็นค่าคำนวณอัตโนมัติ (ตามวันที่เอกสาร / ผู้ขาย / เงื่อนไขชำระเงิน)'


class PurchaseOrder(models.Model):
    _inherit = 'purchase.order'

    payment_date = fields.Date(tracking=True)
    payment_date_manual = fields.Date(tracking=True)

    @api.model_create_multi
    def create(self, vals_list):
        orders = super().create(vals_list)
        _log_manual_date_at_creation(orders)
        return orders

    def write(self, vals):
        _log_sync_source(self, vals, ('payment_date', 'payment_date_manual'))
        return super().write(vals)

    def _track_get_default_log_message(self, changes):
        if 'payment_date' in changes:
            return _default_payment_log_message(self)
        return super()._track_get_default_log_message(changes)

    def _sync_payment_date_bidirectional(self):
        self.ensure_one()
        source = 'เปลี่ยนตามการซิงก์จากใบสั่งซื้อ %s' % self.name
        return super(PurchaseOrder, self.with_context(
            **{SOURCE_KEY: source}))._sync_payment_date_bidirectional()


class EmployeePurchaseRequisition(models.Model):
    _inherit = 'employee.purchase.requisition'

    payment_date = fields.Date(tracking=True)
    payment_date_manual = fields.Date(tracking=True)

    @api.model_create_multi
    def create(self, vals_list):
        requisitions = super().create(vals_list)
        _log_manual_date_at_creation(requisitions)
        return requisitions

    def write(self, vals):
        _log_sync_source(self, vals, ('payment_date', 'payment_date_manual'))
        return super().write(vals)

    def _track_get_default_log_message(self, changes):
        if 'payment_date' in changes:
            return _default_payment_log_message(self)
        return super()._track_get_default_log_message(changes)

    def _sync_payment_date_to_linked_documents(self):
        self.ensure_one()
        source = 'เปลี่ยนตามการซิงก์จากใบขอซื้อ %s' % self.name
        return super(EmployeePurchaseRequisition, self.with_context(
            **{SOURCE_KEY: source}))._sync_payment_date_to_linked_documents()


class AccountMove(models.Model):
    _inherit = 'account.move'

    invoice_date_due = fields.Date(tracking=True)

    def _mail_track(self, tracked_fields, initial_values):
        # Due date history is wanted for vendor bills only.
        if self.move_type not in BILL_TYPES and 'invoice_date_due' in initial_values:
            initial_values = {
                key: value for key, value in initial_values.items()
                if key != 'invoice_date_due'
            }
        return super()._mail_track(tracked_fields, initial_values)

    def write(self, vals):
        _log_sync_source(self, vals, ('invoice_date_due',))
        return super().write(vals)

    def _sync_due_date_to_source_documents(self):
        self.ensure_one()
        source = 'เปลี่ยนตามการซิงก์จากวันครบกำหนดของบิลผู้ขาย %s' % self.display_name
        return super(AccountMove, self.with_context(
            **{SOURCE_KEY: source}))._sync_due_date_to_source_documents()

    def _sync_monthly_bill_budget(self):
        for move in self:
            source = False
            if move.move_type in BILL_TYPES:
                orders = move._get_related_purchase_order()
                if orders:
                    source = 'ปรับวันครบกำหนดตาม Expected Payment ของใบสั่งซื้อ %s' % (
                        ', '.join(orders.mapped('name')))
            super(AccountMove, move.with_context(
                **{SOURCE_KEY: source}))._sync_monthly_bill_budget()


class BudgetCommitment(models.Model):
    _inherit = 'budget.commitment'

    date = fields.Date(tracking=True)
