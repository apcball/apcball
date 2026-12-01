# -*- coding: utf-8 -*-
import logging
from datetime import date, timedelta
from decimal import Decimal
from markupsafe import escape
from odoo import api, fields, models, _
from odoo.exceptions import UserError

from .budget_utils import (
    RESERVED_PR_STATES,
    SETTLING_KEY,
    collect_analytic_ids_from_lines,
    extract_analytic_amounts,
    find_active_monthly_plans,
    get_first_plan_from_groups,
    format_ignored_analytic_accounts_message,
    format_missing_budget_line_message,
    format_no_analytic_distribution_message,
    split_analytic_totals_by_plan,
)

_logger = logging.getLogger(__name__)

# A refund within this share of the billed unit price counts as a full-price refund.
REFUND_PRICE_TOLERANCE = 0.005

# Keep backward compatibility alias
_extract_po_line_analytic_amounts = extract_analytic_amounts


class PurchaseOrder(models.Model):
    """Extend purchase.order to consume monthly analytic budget on confirmation."""
    _inherit = 'purchase.order'

    payment_date = fields.Date(
        string="Expected Payment",
        compute="_compute_payment_date",
        inverse="_inverse_payment_date",
        store=True,
        readonly=False
    )
    payment_date_manual = fields.Date(
        string="Manual Expected Payment",
        copy=False,
    )

    monthly_budget_check_result = fields.Html(
        string='Monthly Budget Check',
        compute='_compute_monthly_budget_check',
    )

    buz_budget_approval_id = fields.Many2one(
        'buz.monthly.budget.approval.request',
        string='Monthly Budget Approval Request',
        compute='_compute_budget_approval_id',
        store=False,
    )
    buz_budget_approval_state = fields.Selection(
        related='buz_budget_approval_id.state',
        string='Monthly Budget Approval Status',
    )
    budget_warning = fields.Boolean(
        string='Budget Warning',
        compute='_compute_monthly_budget_check'
    )
    is_budget_reserved = fields.Boolean(
        string='Budget Reserved',
        compute='_compute_is_budget_reserved',
    )

    def _compute_is_budget_reserved(self):
        Commitment = self.env['budget.commitment'].sudo()
        for order in self:
            has_commitment = bool(Commitment.search([
                ('document_model', '=', order._name),
                ('document_id', '=', order.id),
                ('state', 'in', ('reserved', 'used')),
                ('budget_source', '=', 'monthly')
            ], limit=1))

            if not has_commitment:
                source_id = order._get_source_requisition_id()
                if source_id and source_id != order.id:
                    has_commitment = bool(Commitment.search([
                        ('document_model', '=', 'employee.purchase.requisition'),
                        ('document_id', '=', source_id),
                        ('state', 'in', ('reserved', 'used')),
                        ('budget_source', '=', 'monthly')
                    ], limit=1))
                    
            order.is_budget_reserved = has_commitment

    def _compute_budget_approval_id(self):
        ApprovalReq = self.env['buz.monthly.budget.approval.request'].sudo()
        for rec in self:
            req = ApprovalReq.search([
                ('document_type', '=', 'po'),
                ('ref_po_id', '=', rec.id),
            ], limit=1, order='id desc')
            
            if not req and hasattr(rec, 'requisition_order') and rec.requisition_order:
                pr = self.env['employee.purchase.requisition'].sudo().search([('name', '=', rec.requisition_order)], limit=1)
                if pr:
                    req = ApprovalReq.search([
                        ('document_type', '=', 'pr'),
                        ('ref_pr_id', '=', pr.id),
                    ], limit=1, order='id desc')
                    
            rec.buz_budget_approval_id = req

    @api.model_create_multi
    def create(self, vals_list):
        orders = super().create(vals_list)
        orders._reserve_monthly_budget_for_direct_rfq()
        return orders

    @api.depends('date_order', 'partner_id', 'partner_id.property_supplier_payment_term_id')
    def _compute_payment_date(self):
        for order in self:
            if order.payment_date_manual:
                order.payment_date = order.payment_date_manual
                continue
            order.payment_date = order._get_auto_payment_date()

    def _get_auto_payment_date(self):
        self.ensure_one()
        payment_term = self.partner_id.property_supplier_payment_term_id
        p_date = order_date = self.date_order or fields.Date.today()
        if payment_term:
            if hasattr(payment_term, 'compute'):
                res = payment_term.compute(value=1, date_ref=p_date)
                if res and res[0] and res[0][0]:
                    return res[0][0]
            elif hasattr(payment_term, '_compute_terms'):
                try:
                    res = payment_term._compute_terms(
                        date_ref=p_date,
                        currency=self.company_id.currency_id,
                        company=self.company_id,
                        tax_amount=0.0,
                        tax_amount_currency=0.0,
                        untaxed_amount=1.0,
                        untaxed_amount_currency=1.0,
                        sign=1
                    )
                    if res and getattr(res, 'get', None) and res.get('line_ids'):
                        lines = res.get('line_ids')
                        return lines[-1].get('date') if lines else p_date
                    if res and isinstance(res, list):
                        return res[-1].get('date') if res else p_date
                except Exception as e:
                    _logger.warning("biz_monthly_analytic_budget _compute_terms failed: %s", e)

            max_days = 0
            for line in payment_term.line_ids:
                days = getattr(line, 'days', getattr(line, 'nb_days', 0))
                months = getattr(line, 'months', 0)
                total_days = (months * 30) + days
                if total_days > max_days:
                    max_days = total_days
            if max_days > 0:
                return p_date + timedelta(days=max_days)

        return order_date + timedelta(days=30)

    def _inverse_payment_date(self):
        for order in self:
            auto_payment_date = order._get_auto_payment_date()
            order.payment_date_manual = False if order.payment_date == auto_payment_date else order.payment_date

    def write(self, vals):
        result = super().write(vals)
        if any(key in vals for key in ('state', 'payment_date', 'payment_date_manual', 'order_line', 'partner_id')):
            self._reserve_monthly_budget_for_direct_rfq()
        if any(key in vals for key in ('payment_date', 'payment_date_manual', 'partner_id', 'order_line')):
            self._sync_linked_vendor_bills()
            for order in self:
                if order.state in ('purchase', 'done'):
                    order._consume_monthly_analytic_budget()
        # Sync expected payment back to source PR and forward to Bills
        if any(key in vals for key in ('payment_date', 'payment_date_manual')) and not self.env.context.get('skip_expected_payment_sync'):
            for order in self:
                order._sync_payment_date_bidirectional()
        # Recompute existing approval requests when PO lines or amounts change
        _approval_trigger_fields = {
            'order_line', 'payment_date', 'payment_date_manual', 'partner_id',
        }
        if _approval_trigger_fields & set(vals.keys()) and not self.env.context.get('skip_approval_recompute'):
            for order in self:
                order._recompute_budget_approval_request()
        return result

    def _sync_payment_date_bidirectional(self):
        """Sync PO expected payment date back to source PR and forward to Bills."""
        self.ensure_one()
        if not self.payment_date:
            return
        # Sync back to source PR
        source_pr = self._get_source_requisition()
        if source_pr and source_pr.payment_date != self.payment_date:
            source_pr.sudo().with_context(skip_expected_payment_sync=True).write({
                'payment_date': self.payment_date,
                'payment_date_manual': self.payment_date,
            })
            # Re-reserve PR budget with new date
            if source_pr.state in RESERVED_PR_STATES:
                source_pr._reserve_monthly_analytic_budget()
        # Sync forward to linked Bills
        self._sync_linked_vendor_bills()

    def _sync_linked_vendor_bills(self):
        """Refresh linked vendor bills when the PO expected payment changes."""
        AccountMove = self.env['account.move'].sudo()
        for order in self:
            bills = AccountMove.search([
                ('move_type', 'in', ('in_invoice', 'in_refund')),
                ('company_id', '=', order.company_id.id),
                '|',
                ('invoice_line_ids.purchase_line_id.order_id', '=', order.id),
                ('invoice_origin', '=', order.name),
            ])
            if not bills and hasattr(order, 'requisition_order') and order.requisition_order:
                bills = AccountMove.search([
                    ('move_type', 'in', ('in_invoice', 'in_refund')),
                    ('company_id', '=', order.company_id.id),
                    ('invoice_origin', '=', order.requisition_order),
                ])
            for bill in bills:
                if bill._get_related_purchase_order() != order:
                    continue
                bill._sync_monthly_bill_budget()

    @api.depends('order_line.price_subtotal', 'order_line.analytic_distribution', 'payment_date')
    def _compute_monthly_budget_check(self):
        for order in self:
            target_date = order.payment_date
            if not target_date or not order.order_line:
                order.monthly_budget_check_result = ''
                order.budget_warning = False
                continue

            analytic_totals = {}
            for line in order.order_line:
                for account_id, amount in extract_analytic_amounts(line):
                    analytic_totals[account_id] = analytic_totals.get(account_id, 0.0) + amount

            grouped_totals, ignored_totals = split_analytic_totals_by_plan(
                self.env, target_date, order.company_id.id, analytic_totals,
            )

            if not grouped_totals:
                if ignored_totals:
                    ignored_names = ', '.join(
                        escape(name)
                        for name in self.env['account.analytic.account'].browse(
                            list(ignored_totals.keys())
                        ).mapped('display_name')
                    )
                    order.monthly_budget_check_result = _(
                        '<div class="alert alert-info">%s</div>'
                    ) % format_ignored_analytic_accounts_message(ignored_names)
                else:
                    order.monthly_budget_check_result = _(
                        '<div class="alert alert-info">'
                        '%s'
                        '</div>'
                    ) % format_no_analytic_distribution_message()
                order.budget_warning = False
                continue

            html_parts = []
            has_warning = False
            AnalyticAccount = self.env['account.analytic.account']
            BudgetLine = self.env['monthly.budget.line']
            for plan, plan_totals in grouped_totals:
                uncovered = {
                    account_id: amount for account_id, amount in plan_totals.items()
                    if not order._pr_covers_budget(plan, account_id)
                }
                if not uncovered:
                    html_parts.append(
                        _(
                            '<div class="alert alert-success"><strong>Budget Covered by PR:</strong> '
                            'งบประมาณถูกจองและตรวจสอบผ่าน PR ต้นทางเรียบร้อยแล้ว (%s)</div>'
                        ) % escape(plan.name)
                    )
                    continue

                for account_id, po_amt in uncovered.items():
                    analytic = AnalyticAccount.browse(account_id)
                    if not analytic.exists():
                        continue
                    budget_line = BudgetLine._find_budget_line(plan, {'analytic_account_id': account_id}, log_fallback=False)
                    if not budget_line:
                        html_parts.append(
                            '<div class="alert alert-warning">%s</div>'
                            % format_missing_budget_line_message(analytic.name, plan.name)
                        )
                        continue
                    budget_line = budget_line[0]

                    total_committed = budget_line.reserved_amount + budget_line.used_amount
                    if not order._is_counted_in_monthly_budget_reserve(plan):
                        total_committed += po_amt

                    remaining = budget_line.budget_amount - total_committed
                    is_over = remaining < 0
                    if is_over:
                        has_warning = True
                    status_class = 'danger' if is_over else 'success'
                    status_icon = '&#10060;' if is_over else '&#9989;'
                    html_parts.append(
                        '<div class="card mb-2 border-%s">'
                        '<div class="card-body p-2">'
                        '<h6 class="card-title">%s %s <small class="text-muted">(%s)</small></h6>'
                        '<table class="table table-sm table-borderless mb-0">'
                        '<tr><td>%s</td><td class="text-end">%s</td></tr>'
                        '<tr><td>%s</td><td class="text-end">%s</td></tr>'
                        '<tr><td>%s</td><td class="text-end">%s</td></tr>'
                        '<tr class="border-top"><td><strong>%s</strong></td>'
                        '<td class="text-end text-%s"><strong>%s %s</strong></td></tr>'
                        '</table></div></div>' % (
                            status_class, status_icon, analytic.name, escape(plan.name),
                            _('Monthly Budget'), '{:,.2f}'.format(budget_line.budget_amount),
                            _('Reserved + Used'), '{:,.2f}'.format(budget_line.reserved_amount + budget_line.used_amount),
                            _('This PO'), '{:,.2f}'.format(po_amt),
                            _('Remaining After'), status_class,
                            '{:,.2f}'.format(remaining),
                            _('OK') if not is_over else _('Exceeded!'),
                        )
                    )
            order.monthly_budget_check_result = ''.join(html_parts)
            order.budget_warning = has_warning

    def _reserve_monthly_budget_for_direct_rfq(self):
        """Reserve monthly budget immediately for direct RFQs / POs without a PR."""
        for order in self:
            target_date = order.payment_date
            if not target_date:
                continue
            # Only reserve while the PO is still before confirmation.
            if order.state not in ('draft', 'sent', 'to approve'):
                continue
            # An order under a PR reserves as bookkeeping of that PR: whoever edits
            # it must not need budget access rights for it.
            if order._get_source_requisition():
                order = order.sudo()
            BudgetLine = order.env['monthly.budget.line']
            engine = order.env['budget.engine']
            AnalyticAccount = order.env['account.analytic.account']
            own_before = order._get_own_reservation_snapshot()
            analytic_totals = {}
            for line in order.order_line:
                for account_id, amount in extract_analytic_amounts(line, BudgetLine):
                    analytic_totals[account_id] = analytic_totals.get(account_id, 0.0) + amount

            grouped_totals, _ignored_totals = split_analytic_totals_by_plan(
                self.env, target_date, order.company_id.id, analytic_totals,
            )
            if not grouped_totals:
                continue

            for plan, plan_totals in grouped_totals:
                covered = {
                    account_id for account_id in plan_totals
                    if order._pr_covers_budget(plan, account_id)
                }
                # The PR holds these amounts: an own reservation (in whatever month
                # it was left) would count them twice.
                order._release_own_reservations(covered)
                plan_totals = {
                    account_id: amount for account_id, amount in plan_totals.items()
                    if account_id not in covered
                }
                if not plan_totals:
                    continue
                BudgetLine._lock_budget_lines(list(plan_totals.keys()), plan.id)
                plan._refresh_budget_snapshot(refresh_report=False)

                for account_id, amount in plan_totals.items():
                    if not amount:
                        continue
                    analytic = AnalyticAccount.browse(account_id)
                    if not analytic.exists():
                        continue
                    if not BudgetLine._find_budget_line(plan, {'analytic_account_id': account_id}, log_fallback=False):
                        continue

                    existing = self.env['budget.commitment'].sudo().search([
                        ('document_model', '=', order._name),
                        ('document_id', '=', order.id),
                        ('analytic_account_id', '=', account_id),
                        ('budget_source', '=', 'monthly'),
                        ('state', '=', 'reserved'),
                    ], limit=1)
                    if existing:
                        if existing.amount != amount or existing.date != target_date:
                            existing.write({
                                'amount': amount,
                                'date': target_date,
                                'note': _('Reserved from PO %s - %s') % (order.name, analytic.name),
                            })
                        continue

                    engine.reserve_budget({
                        'budget_source': 'monthly',
                        'document_model': order._name,
                        'document_id': order.id,
                        'amount': amount,
                        'date': target_date,
                        'company_id': order.company_id.id,
                        'analytic_account_id': account_id,
                        'note': _('Reserved from PO %s - %s') % (order.name, analytic.name),
                    })

                plan._refresh_budget_snapshot(refresh_report=True)

            # What this order now holds, its PR must not hold too (and vice versa).
            if order._get_own_reservation_snapshot() != own_before:
                order._settle_with_requisition()

    def _get_own_reservation_snapshot(self):
        """Comparable picture of the commitments filed under these orders."""
        if not self:
            return []
        return sorted(
            (c.document_id, c.analytic_account_id.id, c.amount, c.date, c.state)
            for c in self.env['budget.commitment'].sudo().search([
                ('document_model', '=', self._name),
                ('document_id', 'in', self.ids),
                ('budget_source', '=', 'monthly'),
                ('state', 'in', ('reserved', 'used')),
            ])
        )

    def _settle_with_requisition(self):
        """Bring the source PR in line after this draft order changed what it holds.

        Not used while orders are being bought: the PR reservation is then theirs."""
        self.ensure_one()
        if self.env.context.get(SETTLING_KEY):
            return
        requisition = self._get_source_requisition()
        if requisition and not requisition._get_linked_confirmed_pos():
            requisition._settle_order_budgets()

    def _release_own_reservations(self, account_ids=None):
        """Release reservations filed under this order itself; optionally only
        those of ``account_ids``. Returns whether anything was released."""
        self.ensure_one()
        if account_ids is not None and not account_ids:
            return False
        domain = [
            ('document_model', '=', self._name),
            ('document_id', '=', self.id),
            ('budget_source', '=', 'monthly'),
            ('state', '=', 'reserved'),
        ]
        if account_ids is not None:
            domain.append(('analytic_account_id', 'in', list(account_ids)))
        own = self.env['budget.commitment'].sudo().search(domain)
        if own:
            own.action_release()
        return bool(own)

    def action_check_monthly_budget(self):
        """Button action to trigger monthly budget check recomputation."""
        self.ensure_one()
        self._compute_monthly_budget_check()
        return True

    def action_request_monthly_budget_approval(self):
        """Submit a monthly budget approval request when budget is exceeded."""
        self.ensure_one()
        target_date = self.payment_date
        analytic_totals = {}
        for line in self.order_line:
            for account_id, amount in extract_analytic_amounts(line):
                analytic_totals[account_id] = analytic_totals.get(account_id, 0.0) + amount

        grouped_totals, _ignored_totals = split_analytic_totals_by_plan(
            self.env, target_date, self.company_id.id, analytic_totals,
        )
        if not grouped_totals:
            return

        # Document Amount = actual PO total untaxed
        po_amount = self.amount_untaxed
        # Analytic Amount = allocated amounts of the accounts covered by a budget plan
        # (a line may carry other analytic accounts, e.g. BU/project, that have no budget line)
        analytic_amount = sum(sum(totals.values()) for _plan, totals in grouped_totals)
        
        limit_amt = 0.0
        used = 0.0
        reserved = 0.0
        AnalyticAccount = self.env['account.analytic.account']
        BudgetLine = self.env['monthly.budget.line']
        budget_line_names = []
        for plan, plan_totals in grouped_totals:
            po_already_reserved = self._is_counted_in_monthly_budget_reserve(plan)
            for account_id, amt in plan_totals.items():
                analytic = AnalyticAccount.browse(account_id)
                if not analytic.exists():
                    continue
                bl = BudgetLine._find_budget_line(plan, {'analytic_account_id': account_id}, log_fallback=False)
                if bl:
                    limit_amt += bl.budget_amount
                    used += bl.used_amount
                    if not po_already_reserved and not self._pr_covers_budget(plan, account_id):
                        reserved += bl.reserved_amount + amt
                    else:
                        reserved += bl.reserved_amount
                    budget_line_names.append('%s (%s)' % (bl.analytic_account_id.name, plan.name))
                
        overage = max(0.0, used + reserved - limit_amt)
        primary_plan = get_first_plan_from_groups(grouped_totals)

        return {
            'name': _('Request Monthly Budget Approval'),
            'type': 'ir.actions.act_window',
            'res_model': 'monthly.budget.request.reason.wizard',
            'view_mode': 'form',
            'target': 'new',
            'context': {
                'default_document_type': 'po',
                'default_ref_id': self.id,
                'default_budget_line_names': ', '.join(budget_line_names),
                'default_amount_requested': po_amount,
                'default_amount_analytic': analytic_amount,
                'default_amount_used': used,
                'default_amount_reserved': reserved,
                'default_amount_limit': limit_amt,
                'default_amount_overage': overage,
                'default_plan_id': primary_plan.id if primary_plan else False,
            }
        }

    def _recompute_budget_approval_request(self):
        """Recompute amounts on existing pending/approved budget approval requests
        when the PO is modified (lines changed, amounts changed, etc.)."""
        self.ensure_one()
        ApprovalReq = self.env['buz.monthly.budget.approval.request'].sudo()
        requests = ApprovalReq.search([
            ('document_type', '=', 'po'),
            ('ref_po_id', '=', self.id),
            ('state', 'in', ('pending', 'approved')),
        ])
        source_pr = self._get_source_requisition()
        if source_pr:
            requests |= ApprovalReq.search([
                ('document_type', '=', 'pr'),
                ('ref_pr_id', '=', source_pr.id),
                ('state', 'in', ('pending', 'approved')),
            ])
        if not requests:
            return

        affected_plans = requests._refresh_amounts_from_source_document()
        if affected_plans:
            for plan in self.env['monthly.budget.plan'].browse(list(affected_plans)):
                plan._refresh_budget_snapshot(refresh_report=False)

    def button_confirm(self):
        """On PO confirmation: consume monthly analytic budget reservations."""
        # Check budget before confirmation
        for order in self:
            order._check_monthly_analytic_budget_limit()
        result = super().button_confirm()
        for order in self:
            order._consume_monthly_analytic_budget()
        # The PR reservation now belongs to the orders just confirmed: the other
        # draft orders of those PRs reserve their own budget.
        requisitions = self.env['employee.purchase.requisition'].sudo()
        for order in self.filtered(lambda o: o.state in ('to approve', 'purchase', 'done')):
            requisitions |= order._get_source_requisition()
        requisitions._reserve_uncovered_draft_orders()
        # Refresh materialized view after budget consumption
        try:
            self.env['monthly.budget.report'].schedule_materialized_view_refresh()
        except Exception as e:
            _logger.warning('Could not refresh monthly_budget_report MV after PO confirm: %s', e)
        return result

    def action_submit_for_review(self):
        """Check budget before submitting for review."""
        for order in self:
            order._check_monthly_analytic_budget_limit()
        if hasattr(super(), 'action_submit_for_review'):
            return super().action_submit_for_review()
        return True

    def _check_monthly_analytic_budget_limit(self):
        """Verify budget before PO confirmation or submission."""
        self.ensure_one()

        # Allow tests to bypass budget check
        if self.env.context.get('bypass_budget_check'):
            return True
        ApprovalReq = self.env['buz.monthly.budget.approval.request'].sudo()

        # 1. Check if an approved budget request exists for THIS PO
        approved_po = ApprovalReq.search([
            ('document_type', '=', 'po'),
            ('ref_po_id', '=', self.id),
            ('state', '=', 'approved'),
        ])
        # An approval only counts for the budget month / plan it was given for.
        if any(request._covers_document(self) for request in approved_po):
            return  # Bypass

        # 2. A source PR only skips the check for the analytics it has actually
        #    reserved in the plan of this PO's payment month (checked per analytic).
        target_date = self.payment_date
        if not target_date:
            return

        analytic_totals = {}
        for line in self.order_line:
            for account_id, amount in extract_analytic_amounts(line):
                analytic_totals[account_id] = analytic_totals.get(account_id, 0.0) + amount

        grouped_totals, _ignored_totals = split_analytic_totals_by_plan(
            self.env, target_date, self.company_id.id, analytic_totals,
        )
        if not grouped_totals:
            raise UserError(_('ไม่พบแผนงบประมาณรายเดือน (Budget Plan) ที่รองรับสำหรับวันที่คาดว่าจะชำระเงินของเอกสารนี้'))

        AnalyticAccount = self.env['account.analytic.account']
        BudgetLine = self.env['monthly.budget.line']
        violations = []
        for plan, plan_totals in grouped_totals:
            for account_id, po_amt in plan_totals.items():
                analytic = AnalyticAccount.browse(account_id)
                if not analytic.exists():
                    continue
                if self._pr_covers_budget(plan, account_id):
                    continue
                budget_line = BudgetLine._find_budget_line(plan, {'analytic_account_id': account_id})
                if not budget_line:
                    raise UserError(format_missing_budget_line_message(analytic.name, plan.name))

                budget_line = budget_line[:1] or budget_line
                total_committed = budget_line.reserved_amount + budget_line.used_amount
                if not self._is_counted_in_monthly_budget_reserve(plan):
                    total_committed += po_amt

                if total_committed > budget_line.budget_amount:
                    violations.append({
                        'analytic': '%s (%s)' % (analytic.name, plan.name),
                        'budget': budget_line.budget_amount,
                        'committed': total_committed,
                        'overage': total_committed - budget_line.budget_amount,
                    })

        if violations:
            msg_lines = [_('Monthly Analytic Budget Exceeded!\n')]
            for v in violations:
                msg_lines.append(_(
                    'Analytic: %s\n'
                    '  Budget: %s | Committed: %s | Over by: %s\n'
                ) % (
                    v['analytic'],
                    '{:,.2f}'.format(v['budget']),
                    '{:,.2f}'.format(v['committed']),
                    '{:,.2f}'.format(v['overage']),
                ))
            
            msg_lines.append(_('\nPlease click "Request Budget Approval" button to submit an approval request.'))
            raise UserError('\n'.join(msg_lines))

    def _consume_monthly_analytic_budget(self):
        """
        Hold the unbilled amount of confirmed orders in their budget months.
        Called after PO confirmation and whenever bills or dates change.

        Orders of one PR book under the PR identity, with one reservation per
        analytic and per payment month: an order never moves another order's
        amount into its own month.

        Flow (concurrency-safe):
        1. Sum the unbilled amounts per payment month and analytic.
        2. Acquire FOR UPDATE row-level lock on matching budget lines, month by month.
        3. Re-read fresh data AFTER lock.
        4. Create/update commitment audit records.
        """
        self.ensure_one()
        BudgetLine = self.env['monthly.budget.line']
        AnalyticAccount = self.env['account.analytic.account']

        # POs booked together under one PR identity (a single PO books under itself)
        orders = self._get_budget_document_orders()

        buckets = {}
        for order in orders:
            target_date = order._get_budget_target_date()
            if not target_date:
                continue
            bucket = buckets.setdefault((target_date.year, target_date.month), {
                'date': target_date, 'orders': self.browse(), 'totals': {}})
            bucket['date'] = min(bucket['date'], target_date)
            bucket['orders'] |= order
            for account_id, amount in order._get_unbilled_amounts().items():
                bucket['totals'][account_id] = bucket['totals'].get(account_id, 0.0) + amount
        if not buckets:
            return

        # The month of this order comes first: it takes over a record left elsewhere.
        own_date = self._get_budget_target_date()
        own_month = (own_date.year, own_date.month) if own_date else False

        bookings = {}  # {account_id: [(month, bucket, amount)]}
        plans = self.env['monthly.budget.plan']
        for month in sorted(buckets):
            bucket = buckets[month]
            grouped_totals, _ignored_totals = split_analytic_totals_by_plan(
                self.env, bucket['date'], self.company_id.id, bucket['totals'],
            )
            for plan, plan_totals in grouped_totals:
                BudgetLine._lock_budget_lines(list(plan_totals.keys()), plan.id)
                plan._refresh_budget_snapshot(refresh_report=False)
                plans |= plan
                for account_id, amount in plan_totals.items():
                    if not AnalyticAccount.browse(account_id).exists():
                        continue
                    if not BudgetLine._find_budget_line(plan, {'analytic_account_id': account_id}):
                        continue
                    bookings.setdefault(account_id, []).append((month, bucket, amount))

        account_ids = {account_id for bucket in buckets.values() for account_id in bucket['totals']}
        for account_id in sorted(account_ids):
            found = sorted(
                bookings.get(account_id, []),
                key=lambda booking: (booking[0] != own_month, booking[0]))
            owed = {
                month: bucket['totals'][account_id]
                for month, bucket in buckets.items() if account_id in bucket['totals']}
            self._book_unbilled_amounts(account_id, found, owed, orders)

        for plan in plans:
            plan._refresh_budget_snapshot(refresh_report=True)

    def _get_budget_target_date(self):
        """Date deciding the budget month of this order."""
        self.ensure_one()
        return self.payment_date or (self.date_order.date() if self.date_order else False)

    def _get_unbilled_amounts(self):
        """``{analytic id: amount not billed yet}`` of this order; analytics that
        are fully billed are listed with zero."""
        self.ensure_one()
        BudgetLine = self.env['monthly.budget.line']
        totals = {}
        for line in self.order_line:
            # Find billed qty including draft and posted bills (excluding cancelled)
            invoice_lines = line.invoice_lines.filtered(lambda l: l.move_id.state != 'cancel')
            billed_qty = self._get_budget_billed_qty(line, invoice_lines)

            # Unbilled stays between nothing and the ordered quantity
            unbilled_qty = min(max(0.0, line.product_qty - billed_qty), line.product_qty)
            ratio = (unbilled_qty / line.product_qty) if line.product_qty else 0.0

            for account_id, amount in extract_analytic_amounts(line, BudgetLine):
                totals[account_id] = totals.get(account_id, 0.0) + max(amount * ratio, 0.0)
        return totals

    def _book_unbilled_amounts(self, account_id, bookings, owed, orders):
        """Make the reservations of one analytic match ``bookings``, a list of
        ``(month, bucket, amount)`` for the months that can be booked.

        ``owed`` is the unbilled amount of ``orders`` per payment month. A
        reservation in a month where nothing is owed is moved or released. One in
        a month that cannot be booked now is never moved, only trimmed down to
        what it still has to show."""
        engine = self.env['budget.engine']
        Commitment = self.env['budget.commitment'].sudo()
        Impact = self.env['monthly.budget.impact']
        analytic = self.env['account.analytic.account'].browse(account_id)
        document_model, document_id = self._get_budget_document_identity()
        identity = [
            ('document_model', '=', document_model),
            ('document_id', '=', document_id),
            ('analytic_account_id', '=', account_id),
            ('budget_source', '=', 'monthly'),
        ]
        reserved = Commitment.search(identity + [('state', '=', 'reserved')], order='id')

        def month_of(commitment):
            return (commitment.date.year, commitment.date.month) if commitment.date else False

        def in_month(month):
            return reserved.filtered(lambda c: month_of(c) == month)

        unbookable = reserved.filtered(
            lambda c: not Impact._budget_line(analytic, c.date, c.company_id))
        unrecorded = (
            self._get_unrecorded_billed_amounts(orders, account_id) if unbookable else {})
        # A closed record may be all that shows a bill or an order: never moved.
        stale = reserved.filtered(lambda c: month_of(c) not in owed) - unbookable

        if bookings:
            owing = [booking[0] for booking in bookings if booking[2]]
            if not owing and not any(in_month(booking[0]) for booking in bookings):
                owing = [bookings[0][0]]  # nothing unbilled: one record shows it

            for month, bucket, amount in bookings:
                current = in_month(month)
                if not current and month not in owing:
                    continue
                note = _('Reserved (Unbilled) by PO %s - %s') % (
                    ', '.join(bucket['orders'].mapped('name')), analytic.name)
                commitment = current[:1]
                if len(current) > 1:
                    current[1:].action_release()
                if not commitment:
                    commitment, stale = stale[:1], stale[1:]
                if commitment:
                    if commitment.amount != amount or commitment.date != bucket['date']:
                        commitment.write(
                            {'amount': amount, 'date': bucket['date'], 'note': note})
                else:
                    engine.reserve_budget({
                        'budget_source': 'monthly',
                        'document_model': document_model,
                        'document_id': document_id,
                        'amount': amount,
                        'date': bucket['date'],
                        'company_id': self.company_id.id,
                        'analytic_account_id': account_id,
                        'note': note,
                    })

                # When orders book under their source PR identity, the reservation
                # an order made at RFQ stage would double-count the same amount.
                if document_model != self._name:
                    own_reserved = Commitment.search([
                        ('document_model', '=', self._name),
                        ('document_id', 'in', bucket['orders'].ids),
                        ('analytic_account_id', '=', account_id),
                        ('budget_source', '=', 'monthly'),
                        ('state', '=', 'reserved'),
                    ])
                    if own_reserved:
                        own_reserved.action_release()

            if stale:
                stale.action_release()

            stale_used = Commitment.search(identity + [('state', '=', 'used')])
            if stale_used:
                stale_used.action_release()

        self._trim_unbookable_reservations(unbookable.exists().filtered(
            lambda c: c.state == 'reserved'), owed, unrecorded)

    @api.model
    def _get_unrecorded_billed_amounts(self, orders, account_id):
        """``{(year, month): amount}`` billed on the lines of ``orders`` for the
        analytic that the bill does not book itself, by the month it is due.

        Counted from the billed order lines, so a bill that nets to nothing
        (deposit offset, receipt booked elsewhere) is still seen: when in doubt a
        closed month keeps its record. A bill of several requisitions or orders
        shares what it books between them, by the amount each is billed."""
        Commitment = self.env['budget.commitment'].sudo()
        BudgetLine = self.env['monthly.budget.line']
        result = {}
        lines = orders.sudo().order_line.invoice_lines.filtered(
            lambda l: l.move_id.state != 'cancel')
        for bill in lines.move_id:
            sign = -1.0 if bill.move_type == 'in_refund' else 1.0

            def billed_on(bill_lines):
                return sign * sum(
                    amount
                    for line in bill_lines
                    for line_account_id, amount in extract_analytic_amounts(line, BudgetLine)
                    if line_account_id == account_id
                )

            billed = billed_on(lines.filtered(lambda l: l.move_id == bill))
            if billed <= 0:
                continue
            booked = sum(Commitment.search([
                ('document_model', '=', bill._name),
                ('document_id', '=', bill.id),
                ('analytic_account_id', '=', account_id),
                ('budget_source', '=', 'monthly'),
                ('state', 'in', ('reserved', 'used')),
            ]).mapped('amount'))
            of_all_orders = billed_on(bill.sudo().line_ids.filtered('purchase_line_id'))
            if of_all_orders > billed:
                booked *= billed / of_all_orders
            missing = billed - booked
            if bill.company_id.currency_id.compare_amounts(missing, 0.0) > 0:
                date_due = bill._get_bill_target_date()
                month = (date_due.year, date_due.month) if date_due else False
                result[month] = result.get(month, 0.0) + missing
        return result

    @api.model
    def _trim_unbookable_reservations(self, reservations, owed, unrecorded):
        """Bring reservations of one analytic, in months that cannot be booked
        now, down to what they still have to show. Never raises or moves one.

        ``owed``: ``{month: unbilled amount of the orders paying in it}``;
        ``unrecorded``: ``{month: billed amount that no bill books itself}``.
        A reservation also keeps room for what cannot be shown in its own month:
        what another closed month owes beyond its reservations (if it has any),
        and billed amounts that nothing else shows."""
        by_month = {}
        for commitment in reservations.sorted('id'):
            month = (commitment.date.year, commitment.date.month)
            by_month[month] = by_month.get(month, commitment.browse()) | commitment
        if not by_month:
            return
        analytic, company = reservations[0].analytic_account_id, reservations[0].company_id
        Impact = self.env['monthly.budget.impact']

        def closed(month):
            if not month:
                return False
            first_day = date(month[0], month[1], 1)
            return bool(
                Impact._budget_line(analytic, first_day, company, states=('closed',))
                and not Impact._budget_line(analytic, first_day, company))

        needed, elsewhere = {}, 0.0
        for month, records in by_month.items():
            needed[month] = owed.get(month, 0.0) + unrecorded.get(month, 0.0)
            short = max(needed[month] - sum(records.mapped('amount')), 0.0)
            # Where no plan was ever closed, the orders are booked once there is
            # one: only the billed part has to be kept somewhere else.
            elsewhere += short if closed(month) else min(short, unrecorded.get(month, 0.0))
        for month in set(owed) | set(unrecorded):
            if month not in by_month:
                elsewhere += unrecorded.get(month, 0.0)
                if closed(month):
                    elsewhere += owed.get(month, 0.0)

        changed = False
        for month in sorted(by_month):
            records = by_month[month]
            extra = min(max(sum(records.mapped('amount')) - needed[month], 0.0), elsewhere)
            keep = needed[month] + extra
            elsewhere -= extra
            for commitment in records:
                currency = commitment.company_id.currency_id
                amount = min(commitment.amount, keep)
                keep -= amount
                if currency.is_zero(amount):
                    commitment.action_release()
                elif currency.compare_amounts(amount, commitment.amount):
                    commitment.write({'amount': amount})
                else:
                    continue
                changed = True
        if changed:
            # Closed plans are not refreshed by the commitment itself.
            self.env['monthly.budget.line'].invalidate_model(
                ['reserved_amount', 'used_amount', 'available_amount'])
            self.env['monthly.budget.report'].schedule_materialized_view_refresh()

    @api.model
    def _get_budget_billed_qty(self, order_line, invoice_lines):
        """Quantity of ``order_line`` that is billed, for the unbilled reservation.

        A vendor refund at (about) the billed unit price returns the goods or
        reverses the bill: its quantity is billable again. A refund at a lower
        unit price is a price reduction: it lowers the spend through its own
        commitment and gives no quantity back."""
        refunds = invoice_lines.filtered(lambda l: l.move_id.move_type == 'in_refund')
        bills = invoice_lines - refunds
        billed_qty = sum(bills.mapped('quantity'))
        if not refunds:
            return billed_qty
        ordered_price = (order_line.price_subtotal / order_line.product_qty
                         if order_line.product_qty else 0.0)
        for refund in refunds:
            if not refund.quantity:
                continue
            reference = [
                bill.price_subtotal / bill.quantity for bill in bills
                if bill.quantity > 0 and bill.currency_id == refund.currency_id
            ]
            if refund.currency_id == order_line.currency_id:
                reference.append(ordered_price)
            unit_price = refund.price_subtotal / refund.quantity
            lowest = min(reference, default=0.0)
            if not reference or unit_price >= lowest - abs(lowest) * REFUND_PRICE_TOLERANCE:
                billed_qty -= refund.quantity
        return billed_qty

    def _get_budget_document_orders(self):
        """POs whose unbilled amounts share one budget commitment with this PO.

        A PO books under its source PR, so every confirmed PO of that PR writes to the
        same commitment: it must hold the SUM of their unbilled amounts, not the last
        PO written. A PO without a source PR books under itself."""
        self.ensure_one()
        document_model, document_id = self._get_budget_document_identity()
        if document_model == self._name:
            return self
        req = self.env['employee.purchase.requisition'].sudo().browse(document_id)
        if not req.exists():
            return self
        siblings = self.sudo().search([
            ('company_id', '=', self.company_id.id),
            ('state', 'in', ('to approve', 'purchase', 'done')),
            '|', '|',
            ('requisition_order', '=', req.name),
            ('pr_number', '=', req.name),
            ('origin', '=', req.name),
        ]).filtered(lambda po: po._get_source_requisition() == req)
        return self | siblings

    def _get_source_requisition(self):
        """Return the source employee PR linked to this PO, if any."""
        self.ensure_one()
        Requisition = self.env['employee.purchase.requisition'].sudo()
        for ref in (
            getattr(self, 'requisition_order', '') or '',
            getattr(self, 'pr_number', '') or '',
            self.origin or '',
        ):
            ref = ref.strip()
            if not ref:
                continue
            req = Requisition.search([('name', '=', ref)], limit=1)
            if req:
                return req
        return Requisition.browse()

    def _has_active_source_requisition_for_plan(self, plan):
        """True only when a linked PR is actually reserved by this monthly plan."""
        self.ensure_one()
        req = self._get_source_requisition()
        if not (
            req
            and req.state in RESERVED_PR_STATES
            and req.payment_date
            and plan.date_from <= req.payment_date <= plan.date_to
            and req.company_id.id == plan.company_id.id
        ):
            return False

        plan_analytic_ids = plan.budget_line_ids.mapped('analytic_account_id').ids
        if not plan_analytic_ids:
            return False

        return bool(self.env['budget.commitment'].sudo().search([
            ('document_model', '=', 'employee.purchase.requisition'),
            ('document_id', '=', req.id),
            ('analytic_account_id', 'in', plan_analytic_ids),
            ('budget_source', '=', 'monthly'),
            ('state', 'in', ('reserved', 'used')),
        ], limit=1))

    def _is_counted_in_monthly_budget_reserve(self, plan):
        """Return whether this PO already has an active monthly budget commitment
        inside the period of ``plan``.

        A reservation left in another month does not count for this plan.
        """
        self.ensure_one()
        plan_analytic_ids = plan.budget_line_ids.mapped('analytic_account_id').ids
        if not plan_analytic_ids:
            return False
        return bool(self.env['budget.commitment'].sudo().search([
            ('document_model', '=', self._name),
            ('document_id', '=', self.id),
            ('analytic_account_id', 'in', plan_analytic_ids),
            ('budget_source', '=', 'monthly'),
            ('state', 'in', ('reserved', 'used')),
            ('date', '>=', plan.date_from),
            ('date', '<=', plan.date_to),
        ], limit=1))

    def _pr_covers_budget(self, plan, account_id):
        """True when the source PR holds a reservation for this analytic inside
        the period of ``plan`` that this order can rely on.

        Once other orders of the PR are being bought, the PR reservation only
        holds their unbilled amounts: a draft order then has to hold its own."""
        self.ensure_one()
        requisition = self._get_source_requisition()
        if not requisition:
            return False
        if self.state in ('draft', 'sent'):
            if requisition._get_linked_confirmed_pos():
                return False
            others = requisition._get_draft_order_reservations(account_id, exclude=self)
            if others:
                # Other draft orders already hold part of the request: rely on the
                # PR only when what is left holds this order in full.
                BudgetLine = self.env['monthly.budget.line']
                own_amount = sum(
                    amount
                    for line in self.order_line
                    for line_account_id, amount in extract_analytic_amounts(line, BudgetLine)
                    if line_account_id == account_id
                )
                if self.company_id.currency_id.compare_amounts(
                        requisition._get_requested_amount(account_id) - others,
                        own_amount) < 0:
                    return False
        return bool(self.env['budget.commitment'].sudo().search([
            ('document_model', '=', 'employee.purchase.requisition'),
            ('document_id', '=', requisition.id),
            ('analytic_account_id', '=', account_id),
            ('budget_source', '=', 'monthly'),
            ('state', 'in', ('reserved', 'used')),
            ('amount', '>', 0),
            ('date', '>=', plan.date_from),
            ('date', '<=', plan.date_to),
        ], limit=1))

    def _get_source_requisition_id(self):
        """
        Try to find the source purchase requisition ID that originated this PO.
        Falls back to PO id if not found.
        """
        self.ensure_one()
        req = self._get_source_requisition()
        if req:
            return req.id
        return self.id

    def _get_budget_document_identity(self):
        """Return the document identity used by the budget engine."""
        self.ensure_one()
        source_id = self._get_source_requisition_id()
        if source_id != self.id:
            return 'employee.purchase.requisition', source_id
        return self._name, self.id

    def button_cancel(self):
        """On PO cancel: release any consumed monthly analytic budget amounts."""
        prev_states = {order.id: order.state for order in self}
        result = super().button_cancel()
        for order in self:
            prev_state = prev_states.get(order.id)
            requisition = order._get_source_requisition()
            if prev_state == 'purchase':
                order._release_monthly_analytic_budget_on_cancel()
            elif prev_state in ('draft', 'sent', 'to approve'):
                # Only what this order holds itself: the PR reservation stays for
                # the PR and its other orders.
                released = order._release_own_reservations()
                if released:
                    # What this order had taken over goes back to its PR.
                    order._settle_with_requisition()
                if (prev_state == 'to approve' and requisition
                        and not requisition._get_linked_confirmed_pos()):
                    order._release_monthly_analytic_budget_on_cancel()
            if requisition:
                requisition._rebalance_order_budgets()
        # Refresh materialized view after budget release
        try:
            self.env['monthly.budget.report'].schedule_materialized_view_refresh()
        except Exception as e:
            _logger.warning('Could not refresh monthly_budget_report MV after PO cancel: %s', e)
        return result

    def action_force_cancel_po_with_pr(self):
        """Force cancel a PO and its linked PR, restoring budget. Requires received items to be returned."""
        for order in self:
            # Check if goods need to be returned
            if any(line.qty_received > 0 for line in order.order_line):
                raise UserError(_(
                    'ไม่สามารถยกเลิกใบสั่งซื้อ %s ได้\n'
                    'เนื่องจากมีการรับสินค้าเข้าคลังไปแล้วบางส่วนหรือทั้งหมด\n'
                    'กรุณาทำรายการส่งคืนสินค้า (Return) กลับไปยังผู้จัดจำหน่าย เพื่อให้ยอดรับสินค้า (Received) กลับมาเป็น 0 ก่อน จึงจะสามารถยกเลิกได้'
                ) % order.name)

            # Cancel unfinished pickings
            for pick in order.picking_ids.filtered(lambda p: p.state not in ['done', 'cancel']):
                try:
                    pick.action_cancel()
                except Exception:
                    pass

            # Forcefully set PO to cancel and release budget
            order.write({'state': 'cancel'})
            try:
                order._release_monthly_analytic_budget_on_cancel()
            except Exception:
                pass

            # Find and Cancel Linked PR
            if hasattr(order, 'requisition_order') and order.requisition_order:
                pr = self.env['employee.purchase.requisition'].sudo().search([
                    ('name', '=', order.requisition_order)
                ], limit=1)
                if pr and pr.state not in ['cancelled', 'cancel']:
                    pr.write({'state': 'cancelled'})
                    if hasattr(pr, '_release_monthly_analytic_budget'):
                        try:
                            pr._release_monthly_analytic_budget()
                        except Exception:
                            pass

            # Other orders of the same PR keep their budget.
            requisition = order._get_source_requisition()
            if requisition:
                requisition._rebalance_order_budgets()

    def _release_monthly_analytic_budget_on_cancel(self):
        """Re-open budget amounts when a confirmed PO is cancelled.

        Note: used_amount is a live computed field reading from posted invoices,
        so we don't need to manually adjust it. We only release the audit trail
        (budget.commitment records) via the budget engine.

        A reservation can have been filed under either identity depending on
        whether the PO already had a source PR link *at reservation time*:
        direct-RFQ reservations are filed under the PO's own id, while
        PR-linked ones are filed under the PR's id. Since ``requisition_order``
        can be attached to the PO after the reservation was made,
        ``_get_budget_document_identity()`` (which reflects the *current*
        link) can point at the wrong document and leave the real commitment
        orphaned. Release both identities so the correct one always matches.
        """
        self.ensure_one()
        engine = self.env['budget.engine']

        identities = {(self._name, self.id), self._get_budget_document_identity()}
        for document_model, document_id in identities:
            if document_model == 'employee.purchase.requisition':
                # The other orders of the PR keep what cannot be booked again.
                self.env[document_model].sudo().browse(document_id)._release_before_rebooking()
                continue
            engine.release_budget({
                'budget_source': 'monthly',
                'document_model': document_model,
                'document_id': document_id,
                'amount': 0,
                'company_id': self.company_id.id,
            })

        for plan in find_active_monthly_plans(self.env, self.payment_date, self.company_id.id):
            plan._refresh_budget_snapshot(refresh_report=True)
