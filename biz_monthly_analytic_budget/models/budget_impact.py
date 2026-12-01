# -*- coding: utf-8 -*-
"""
What moving an expected payment date does to monthly budget reservations.

Read-only towards budget data: it warns before saving, writes a chatter log note
after saving and drives the form ribbon. It never blocks a change. Reservations
are changed by the document models and ``budget_moves``, not here.
"""
from collections import defaultdict

from markupsafe import Markup, escape

from odoo import api, fields, models
from odoo.osv import expression
from odoo.tools import format_date

from .budget_utils import (
    BILL_TRIGGERS, BILL_TYPES, DATE_FIELD, PO_TRIGGERS, PR_TRIGGERS,
    extract_analytic_amounts,
)

# Set while the outermost write() runs, so synced documents do not report again.
ROOT_KEY = 'monthly_budget_impact_root'
ACTIVE_STATES = ('reserved', 'used')
# States in which a budget check can still stop the document.
PR_CHECKED_STATES = ('draft', 'waiting_head_approval', 'waiting_purchase_approval')
# 'to approve' is not listed: button_approve() runs no budget check.
PO_CHECKED_STATES = ('draft', 'sent')
# Orders being bought: their unbilled amounts are filed under the PR reservation.
PO_BOUGHT_STATES = ('to approve', 'purchase', 'done')

DOCUMENT_LABEL = {
    'purchase.order': 'ใบสั่งซื้อ',
    'employee.purchase.requisition': 'ใบขอซื้อ',
    'account.move': 'บิลผู้ขาย',
}


def _month(value):
    return (value.year, value.month) if value else False


def _month_label(month):
    return '%02d/%d' % (month[1], month[0]) if month else '-'


def _money(value):
    return '{:,.2f}'.format(value)


def _date_label(env, value):
    return format_date(env, value) if value else '-'


def _doc_label(doc):
    return '%s %s' % (DOCUMENT_LABEL[doc._name], doc.display_name)


def _key(doc):
    return (doc._name, doc.id)


class MonthlyBudgetImpact(models.AbstractModel):
    _name = 'monthly.budget.impact'
    _description = 'Monthly Budget Date Change Impact'

    # ── Linked documents ─────────────────────────────────────────

    @api.model
    def _requisition_orders(self, requisition):
        return self.env['purchase.order'].sudo().search([
            ('company_id', '=', requisition.company_id.id),
            '|', '|',
            ('requisition_order', '=', requisition.name),
            ('pr_number', '=', requisition.name),
            ('origin', '=', requisition.name),
        ])

    @api.model
    def _vendor_bills(self, orders):
        Move = self.env['account.move'].sudo()
        bills = Move.browse()
        for order in orders:
            found = Move.search([
                ('move_type', 'in', BILL_TYPES),
                ('company_id', '=', order.company_id.id),
                '|',
                ('invoice_line_ids.purchase_line_id.order_id', '=', order.id),
                ('invoice_origin', '=', order.name),
            ])
            if not found and order.requisition_order:
                found = Move.search([
                    ('move_type', 'in', BILL_TYPES),
                    ('company_id', '=', order.company_id.id),
                    ('invoice_origin', '=', order.requisition_order),
                ])
            bills |= found.filtered(
                lambda bill: order.id in bill._get_related_purchase_order().ids)
        return bills

    @api.model
    def _bill_follows_order(self, bill):
        """Draft bills whose due date is still driven by the PO."""
        return bill.state == 'draft' and (
            bill.monthly_bill_due_date_from_po or not bill.invoice_date_due)

    @api.model
    def _document_group(self, record):
        """Return ``(moving, linked)`` document lists for a change made on ``record``.

        ``moving`` are the documents whose date follows the change (``record``
        first); ``linked`` additionally holds related bills that keep their date.
        """
        record = record.sudo()
        orders = self.env['purchase.order'].sudo()
        requisitions = self.env['employee.purchase.requisition'].sudo()
        if record._name == 'purchase.order':
            orders = record
            requisitions = record._get_source_requisition().sudo()
        elif record._name == 'employee.purchase.requisition':
            requisitions = record
            orders = self._requisition_orders(record)
        else:
            orders = record._get_related_purchase_order().sudo()
            for order in orders:
                requisitions |= order._get_source_requisition().sudo()
        bills = self._vendor_bills(orders)

        linked = [record]
        for docs in (requisitions, orders, bills):
            linked += [doc for doc in docs if _key(doc) != _key(record)]
        moving = [
            doc for doc in linked
            if _key(doc) == _key(record)
            or doc._name != 'account.move'
            or self._bill_follows_order(doc)
        ]
        return moving, linked

    @api.model
    def _held_by_other_orders(self, record):
        """A draft order whose PR reservation belongs to orders being bought."""
        if record._name != 'purchase.order' or record.state not in ('draft', 'sent'):
            return False
        requisition = record._get_source_requisition()
        return bool(requisition) and bool(requisition._get_linked_confirmed_pos())

    @api.model
    def _relevant_commitments(self, record, docs):
        """Commitments of ``docs`` that are about ``record``."""
        commitments = self._commitments(docs)
        if self._held_by_other_orders(record):
            commitments = commitments.filtered(
                lambda c: c.document_model != 'employee.purchase.requisition')
        sibling_months = self._sibling_only_months(record)
        if sibling_months:
            commitments = commitments.filtered(
                lambda c: c.document_model != 'employee.purchase.requisition'
                or _month(c.date) not in sibling_months)
        return commitments

    @api.model
    def _sibling_only_months(self, record):
        """Months in which the PR of a bought order only holds amounts of the
        other bought orders."""
        if record._name != 'purchase.order' or record.state not in PO_BOUGHT_STATES:
            return set()
        requisition = record._get_source_requisition()
        if not requisition:
            return set()
        others = requisition._get_linked_confirmed_pos() - record.sudo()
        return {
            _month(order._get_budget_target_date()) for order in others
        } - {_month(record._get_budget_target_date())}

    @api.model
    def _has_unbooked_order(self, orders):
        """A bought order still owes an amount in a month without a budget line."""
        Analytic = self.env['account.analytic.account'].sudo()
        for order in orders:
            if order.state not in PO_BOUGHT_STATES or not order.payment_date:
                continue
            for account_id, amount in order._get_unbilled_amounts().items():
                analytic = Analytic.browse(account_id)
                if amount and analytic.exists() and not self._budget_line(
                        analytic, order.payment_date, order.company_id,
                        states=('confirmed', 'closed')):
                    return True
        return False

    # ── Budget data (read only) ──────────────────────────────────

    @api.model
    def _commitments(self, docs):
        Commitment = self.env['budget.commitment'].sudo()
        if not docs:
            return Commitment
        domain = expression.OR([
            [('document_model', '=', doc._name), ('document_id', '=', doc.id)]
            for doc in docs
        ])
        return Commitment.search(expression.AND([domain, [
            ('budget_source', '=', 'monthly'),
            ('state', 'in', ACTIVE_STATES),
        ]])).filtered(lambda c: c.amount and c.analytic_account_id and c.date)

    @api.model
    def _budget_line(self, analytic, date, company, states=('confirmed',)):
        plans = self.env['monthly.budget.plan'].sudo().search([
            ('state', 'in', states),
            ('company_id', '=', company.id),
            ('date_from', '<=', date),
            ('date_to', '>=', date),
        ])
        BudgetLine = self.env['monthly.budget.line'].sudo()
        for plan in plans:
            line = BudgetLine._find_budget_line(
                plan, {'analytic_account_id': analytic.id}, log_fallback=False)
            if line:
                return line
        return BudgetLine

    @api.model
    def _committed_amount(self, line):
        """Reserved + used, the same figure the approval checks compare to the budget."""
        line.invalidate_recordset(['reserved_amount', 'used_amount', 'available_amount'])
        return line.reserved_amount + line.used_amount

    @api.model
    def _has_approved_request(self, doc, target_date=None):
        """An approved request of ``doc`` that is valid on ``target_date``."""
        field = 'ref_po_id' if doc._name == 'purchase.order' else 'ref_pr_id'
        requests = self.env['buz.monthly.budget.approval.request'].sudo().search([
            ('document_type', '=', 'po' if doc._name == 'purchase.order' else 'pr'),
            (field, '=', doc.id),
            ('state', '=', 'approved'),
        ])
        return any(r._covers_document(doc, target_date) for r in requests)

    @api.model
    def _blocked_documents(self, docs, target_date, no_plan=False):
        """Documents that the existing budget checks would still stop."""
        blocked = []
        for doc in docs:
            if doc._name == 'employee.purchase.requisition':
                checked = doc.state in PR_CHECKED_STATES
            elif doc._name == 'purchase.order':
                # A source PR covers the PO where its reservation follows to the
                # new month; without a plan there it cannot.
                checked = (doc.state in PO_CHECKED_STATES
                           and (no_plan or not doc._get_source_requisition()
                                or self._held_by_other_orders(doc)))
            else:
                checked = False
            if checked and not self._has_approved_request(doc, target_date):
                blocked.append(doc)
        return blocked

    @api.model
    def _advice(self, docs, target_date, over, missing, covered):
        """Explain what the existing checks will do in the new month.

        ``over``: a budget line would be exceeded; ``missing``: an analytic has
        no budget line; ``covered``: at least one analytic still has one.
        """
        blocked = self._blocked_documents(docs, target_date, no_plan=missing and not covered)
        names = ', '.join(_doc_label(doc) for doc in blocked)
        lines = []
        if over:
            lines.append(
                '%s จะส่งตรวจ/อนุมัติไม่ได้ ต้องขออนุมัติงบ (ปุ่ม Request Budget Approval)'
                % names if blocked else
                'ระบบไม่บล็อกเอกสารในขั้นปัจจุบัน (ผ่านขั้นตรวจแล้ว / อ้างอิงใบขอซื้อ / '
                'มีคำขอที่อนุมัติแล้ว / เป็นบิล) กรุณาแจ้งผู้ดูแลงบประมาณ')
        if missing and not covered and blocked:
            lines.append(
                '%s จะส่งตรวจ/อนุมัติไม่ได้ เพราะไม่พบแผนงบของเดือนใหม่ ให้ผู้ดูแลงบประมาณ'
                'สร้างแผน/budget line ก่อน (ขออนุมัติงบไม่ได้เมื่อไม่มีแผน)' % names)
        elif missing:
            lines.append(
                'analytic ที่ไม่มี budget line ในเดือนใหม่จะไม่ถูกตรวจงบ กรุณาแจ้งผู้ดูแลงบประมาณ')
        return lines

    @api.model
    def _of_posted_bill(self, commitment):
        if commitment.document_model != 'account.move':
            return False
        return self.env['account.move'].sudo().browse(commitment.document_id).posted_before

    # ── Warning before saving ────────────────────────────────────

    @api.model
    def _preview_warning(self, record, new_date):
        """Onchange warning for moving ``record`` to ``new_date``, or None."""
        origin = record._origin
        if not origin.id or not new_date:
            return None
        old_date = origin[DATE_FIELD[origin._name]]
        if _month(old_date) == _month(new_date):
            return None
        moving_docs, linked_docs = self._document_group(origin)
        to_move = self._relevant_commitments(origin, moving_docs).filtered(
            lambda c: _month(c.date) != _month(new_date))
        if not to_move:
            return None

        amounts = defaultdict(float)
        old_months = defaultdict(set)
        for commitment in to_move:
            analytic = commitment.analytic_account_id
            amounts[analytic] += commitment.amount
            old_months[analytic].add(_month(commitment.date))

        # An order under a PR takes over only its own amount when it moves; the
        # other draft orders keep theirs where they are.
        split_note = False
        if origin._name == 'purchase.order' and origin.state in ('draft', 'sent'):
            requisition = origin._get_source_requisition()
            from_pr = to_move.filtered(
                lambda c: c.document_model == 'employee.purchase.requisition')
            if requisition and from_pr:
                own = defaultdict(float)
                for line in origin.order_line:
                    for account_id, amount in extract_analytic_amounts(line):
                        own[account_id] += amount
                drafts = self._requisition_orders(requisition).filtered(
                    lambda o: o.state in ('draft', 'sent'))
                for analytic in from_pr.analytic_account_id:
                    if analytic.id not in own:
                        continue
                    # The part of the PR not ordered yet follows the PR date.
                    ordered = sum(
                        amount
                        for line in drafts.order_line
                        for account_id, amount in extract_analytic_amounts(line)
                        if account_id == analytic.id)
                    unordered = max(
                        requisition._get_requested_amount(analytic.id) - ordered, 0.0)
                    amounts[analytic] = own[analytic.id] + unordered
                split_note = len(drafts) > 1
        # A bought order takes only its own unbilled part of the PR reservation.
        if origin._name == 'purchase.order' and origin.state in PO_BOUGHT_STATES:
            from_pr = to_move.filtered(
                lambda c: c.document_model == 'employee.purchase.requisition')
            if from_pr:
                own = origin._get_unbilled_amounts()
                for analytic in from_pr.analytic_account_id:
                    held = from_pr.filtered(lambda c: c.analytic_account_id == analytic)
                    amounts[analytic] -= max(
                        sum(held.mapped('amount')) - own.get(analytic.id, 0.0), 0.0)

        lines = [
            'ย้ายวันจ่าย %s → %s (เดือนงบ %s → %s) เอกสารนี้จองงบไว้แล้ว' % (
                _date_label(self.env, old_date), _date_label(self.env, new_date),
                _month_label(_month(old_date)), _month_label(_month(new_date))),
            '',
        ]
        over = missing = covered = False
        for analytic, amount in amounts.items():
            months = ', '.join(_month_label(m) for m in sorted(old_months[analytic]))
            lines.append('• %s: ยอดจองที่เกี่ยวข้อง %s จากเดือน %s' % (
                analytic.display_name, _money(amount), months))
            budget_line = self._budget_line(analytic, new_date, origin.company_id)
            if not budget_line:
                missing = True
                held = to_move.filtered(lambda c: c.analytic_account_id == analytic)
                bills = held.filtered(lambda c: self._of_posted_bill(c))
                if bills == held:
                    outcome = ('บิลที่เคยลงบัญชีแล้วไม่ถูกปล่อยยอด จะบันทึกเป็นยอดใช้จริง'
                               'ตามวันครบกำหนดเมื่อบิลอยู่ในสถานะลงบัญชี')
                else:
                    outcome = ('ยอดจองเดือนเดิมจะถูกปล่อย '
                               '(เอกสารจะไม่มียอดจองจนกว่าจะมีแผน)')
                    if bills:
                        outcome += ' ยกเว้นยอดของบิลที่เคยลงบัญชีแล้ว'
                lines.append('   ⚠ เดือน %s ไม่มีแผนงบ/budget line ของ analytic นี้ %s' % (
                    _month_label(_month(new_date)), outcome))
                continue
            covered = True
            remaining = (budget_line.budget_amount
                         - self._committed_amount(budget_line) - amount)
            if remaining < 0:
                over = True
                lines.append('   ⚠ งบคงเหลือเดือน %s หลังย้าย %s : เกินงบ %s' % (
                    _month_label(_month(new_date)), _money(remaining), _money(-remaining)))
            else:
                lines.append('   งบคงเหลือเดือน %s หลังย้าย %s' % (
                    _month_label(_month(new_date)), _money(remaining)))

        followers = [doc for doc in moving_docs[1:] if doc[DATE_FIELD[doc._name]] != new_date]
        staying = [doc for doc in linked_docs if doc not in moving_docs]
        lines.append('')
        lines.append('เอกสารที่จะขยับตาม: %s' % (
            ', '.join(_doc_label(doc) for doc in followers) or 'ไม่มี'))
        if split_note:
            lines.append('ใบขอซื้อนี้แบ่งหลาย PO: PO ร่างแต่ละใบจะจองงบของตัวเอง')
        if staying:
            lines.append('บิลที่ไม่ขยับ (ลงบัญชีแล้ว/กำหนดวันเอง): %s' % ', '.join(
                doc.display_name for doc in staying))
        if over or missing:
            lines.append('')
            lines += self._advice(moving_docs, new_date, over, missing, covered)
        lines.append('')
        lines.append('เป็นการประมาณการก่อนบันทึก ยังบันทึกได้ตามปกติ ผลจริงจะบันทึกใน chatter')
        return {'warning': {
            'title': 'ย้ายวันจ่าย: กระทบงบ',
            'message': '\n'.join(lines),
        }}

    # ── Result note after saving ─────────────────────────────────

    @api.model
    def _amounts_by_month(self, commitments):
        result = defaultdict(lambda: defaultdict(float))
        for commitment in commitments:
            result[commitment.analytic_account_id.id][_month(commitment.date)] += commitment.amount
        return result

    @api.model
    def _capture(self, records):
        """Snapshot reservations of the documents around ``records`` before a write."""
        captured = []
        for record in records:
            if record._name == 'account.move' and record.move_type not in BILL_TYPES:
                continue
            moving, linked = self._document_group(record)
            commitments = self._relevant_commitments(record, linked)
            if not commitments:
                continue
            captured.append({
                'record': record,
                'moving': moving,
                'linked': linked,
                'date': record[DATE_FIELD[record._name]],
                'dates': {_key(doc): doc[DATE_FIELD[doc._name]] for doc in linked},
                'amounts': self._amounts_by_month(commitments),
            })
        return captured

    @api.model
    def _post_results(self, captured):
        for snapshot in captured:
            record = snapshot['record']
            old_date = snapshot['date']
            new_date = record[DATE_FIELD[record._name]]
            if not new_date or _month(old_date) == _month(new_date):
                continue
            record._message_log(body=self._result_body(snapshot, old_date, new_date))

    @api.model
    def _result_body(self, snapshot, old_date, new_date):
        record = snapshot['record']
        moving, linked = snapshot['moving'], snapshot['linked']
        new_month = _month(new_date)
        commitments = self._relevant_commitments(record, linked)
        after = self._amounts_by_month(commitments)
        # Reservations that should have followed the date (posted bills keep theirs).
        followers = self._amounts_by_month(self._relevant_commitments(record, moving).filtered(
            lambda c: c.document_model != 'account.move' or c.state == 'reserved'))

        def breakdown(by_month):
            return ', '.join(
                '%s = %s' % (_month_label(month), _money(amount))
                for month, amount in sorted(by_month.items())) or 'ไม่มียอดจอง'

        lines = ['ผลกระทบงบจากการย้ายวันจ่าย %s → %s (เดือนงบ %s → %s)' % (
            _date_label(self.env, old_date), _date_label(self.env, new_date),
            _month_label(_month(old_date)), _month_label(new_month))]
        over = missing = covered = left_behind = False
        Analytic = self.env['account.analytic.account'].sudo()
        for analytic_id in sorted(set(snapshot['amounts']) | set(after)):
            analytic = Analytic.browse(analytic_id)
            lines.append('• %s | ยอดจอง/ใช้ ก่อน: %s | หลัง: %s' % (
                analytic.display_name,
                breakdown(snapshot['amounts'].get(analytic_id, {})),
                breakdown(after.get(analytic_id, {}))))
            stale = {
                month: amount for month, amount in followers.get(analytic_id, {}).items()
                if month != new_month
            }
            if stale:
                left_behind = True
                lines.append('   ⚠ ยอดจองไม่ได้ย้ายตาม ยังค้างที่ %s' % breakdown(stale))
            budget_line = self._budget_line(analytic, new_date, record.company_id)
            if not budget_line:
                missing = True
                lines.append('   ⚠ เดือน %s ไม่มีแผนงบ/budget line ของ analytic นี้'
                             % _month_label(new_month))
                if snapshot['amounts'].get(analytic_id) and not after.get(analytic_id):
                    lines.append('   ปล่อยยอดจองเดือนเดิมแล้ว เอกสารไม่มียอดจองของ analytic นี้')
                continue
            covered = True
            remaining = budget_line.budget_amount - self._committed_amount(budget_line)
            if remaining < 0:
                over = True
                lines.append('   ⚠ งบคงเหลือเดือน %s: %s (เกินงบ %s)' % (
                    _month_label(new_month), _money(remaining), _money(-remaining)))
            else:
                lines.append('   งบคงเหลือเดือน %s: %s' % (
                    _month_label(new_month), _money(remaining)))

        moved = []
        for doc in linked:
            before = snapshot['dates'][_key(doc)]
            current = doc[DATE_FIELD[doc._name]]
            if _key(doc) != _key(record) and before != current:
                moved.append('%s (%s → %s)' % (
                    _doc_label(doc), _date_label(self.env, before),
                    _date_label(self.env, current)))
        lines.append('เอกสารที่ขยับตาม: %s' % (', '.join(moved) or 'ไม่มี'))
        lines += self._advice(moving, new_date, over, missing, covered)
        if left_behind and not (over or missing):
            lines.append('กรุณาแจ้งผู้ดูแลงบประมาณให้ตรวจยอดจองที่ค้าง')
        return Markup('<br/>').join(escape(line) for line in lines)

    # ── Ribbon ───────────────────────────────────────────────────

    @api.model
    def _reservation_status(self, record):
        """'reserved_ok', 'reserved_over' or 'not_reserved' from saved commitments."""
        _moving, linked = self._document_group(record)
        commitments = self._relevant_commitments(record, linked)
        if not commitments:
            return 'not_reserved'
        docs = {_key(doc): doc for doc in linked}
        # Orders being bought share the PR reservation, filed in their month.
        bought_months = set()
        for doc in linked:
            if (doc._name == 'purchase.order' and doc.payment_date
                    and doc.state in PO_BOUGHT_STATES):
                bought_months.add(_month(doc.payment_date))
        # Part of a requisition can be held in one month and unbookable in another.
        missing = record._name == 'employee.purchase.requisition' and self._has_unbooked_order(
            [doc for doc in linked if doc._name == 'purchase.order'])
        over = False
        for commitment in commitments:
            doc = docs[(commitment.document_model, commitment.document_id)]
            if doc._name != 'account.move':
                # A source PR reservation must sit in the month of the viewed PO.
                reference = record if record._name == 'purchase.order' else doc
                allowed = {_month(reference.payment_date)}
                if doc._name == 'employee.purchase.requisition' and (
                        record._name != 'purchase.order'
                        or record.state in PO_BOUGHT_STATES):
                    allowed |= bought_months
                if _month(commitment.date) not in allowed:
                    return 'not_reserved'
            budget_line = self._budget_line(
                commitment.analytic_account_id, commitment.date,
                commitment.company_id, states=('confirmed', 'closed'))
            if not budget_line:
                missing = True
            elif record.company_id.currency_id.compare_amounts(
                    self._committed_amount(budget_line), budget_line.budget_amount) > 0:
                over = True
        if over:
            return 'reserved_over'
        return 'not_reserved' if missing else 'reserved_ok'


RIBBON_SELECTION = [
    ('cancel', 'Cancelled'),
    ('pending', 'Pending Budget'),
    ('rejected', 'Budget Rejected'),
    ('approved', 'Budget Approved'),
    ('reserved_over', 'Reserved - Over Budget'),
    ('reserved_ok', 'Reserved - Within Budget'),
    ('not_reserved', 'Not Reserved / No Plan'),
]


def _ribbon_value(record, lines_field):
    if not record.id:
        return False
    if record.state in ('cancel', 'cancelled'):
        return 'cancel'
    if record.buz_budget_approval_state in ('pending', 'rejected'):
        return record.buz_budget_approval_state
    if record._monthly_budget_has_valid_approval(include_source=True):
        return 'approved'
    if not record[lines_field]:
        return False
    return record.env['monthly.budget.impact']._reservation_status(record)


class PurchaseOrder(models.Model):
    _inherit = 'purchase.order'

    monthly_budget_ribbon = fields.Selection(
        RIBBON_SELECTION, compute='_compute_monthly_budget_ribbon')

    @api.depends('state', 'payment_date', 'order_line')
    def _compute_monthly_budget_ribbon(self):
        # Always from saved data, so the ribbon changes after saving, not before.
        for order in self:
            order.monthly_budget_ribbon = _ribbon_value(order._origin, 'order_line')

    @api.onchange('payment_date')
    def _onchange_payment_date_budget_impact(self):
        return self.env['monthly.budget.impact']._preview_warning(self, self.payment_date)

    def write(self, vals):
        if self.env.context.get(ROOT_KEY) or not PO_TRIGGERS.intersection(vals):
            return super().write(vals)
        Impact = self.env['monthly.budget.impact']
        captured = Impact._capture(self)
        result = super(PurchaseOrder, self.with_context(**{ROOT_KEY: True})).write(vals)
        Impact._post_results(captured)
        return result


class EmployeePurchaseRequisition(models.Model):
    _inherit = 'employee.purchase.requisition'

    monthly_budget_ribbon = fields.Selection(
        RIBBON_SELECTION, compute='_compute_monthly_budget_ribbon')

    @api.depends('state', 'payment_date', 'requisition_order_ids')
    def _compute_monthly_budget_ribbon(self):
        for requisition in self:
            requisition.monthly_budget_ribbon = _ribbon_value(
                requisition._origin, 'requisition_order_ids')

    @api.onchange('payment_date')
    def _onchange_payment_date_budget_impact(self):
        return self.env['monthly.budget.impact']._preview_warning(self, self.payment_date)

    def write(self, vals):
        if self.env.context.get(ROOT_KEY) or not PR_TRIGGERS.intersection(vals):
            return super().write(vals)
        Impact = self.env['monthly.budget.impact']
        captured = Impact._capture(self)
        result = super(EmployeePurchaseRequisition, self.with_context(
            **{ROOT_KEY: True})).write(vals)
        Impact._post_results(captured)
        return result


class AccountMove(models.Model):
    _inherit = 'account.move'

    @api.onchange('invoice_date_due')
    def _onchange_invoice_date_due_budget_impact(self):
        if self.move_type not in BILL_TYPES:
            return None
        return self.env['monthly.budget.impact']._preview_warning(self, self.invoice_date_due)

    def write(self, vals):
        if self.env.context.get(ROOT_KEY) or not BILL_TRIGGERS.intersection(vals):
            return super().write(vals)
        Impact = self.env['monthly.budget.impact']
        captured = Impact._capture(self)
        result = super(AccountMove, self.with_context(**{ROOT_KEY: True})).write(vals)
        Impact._post_results(captured)
        return result
