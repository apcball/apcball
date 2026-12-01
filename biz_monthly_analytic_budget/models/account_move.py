# -*- coding: utf-8 -*-
import logging

from odoo import _, api, fields, models

from .budget_utils import (
    RESERVED_PR_STATES,
    collect_analytic_ids_from_lines,
    extract_analytic_amounts,
    find_active_monthly_plan,
    get_first_plan_from_groups,
    split_analytic_totals_by_plan,
)

_logger = logging.getLogger(__name__)


class AccountMove(models.Model):
    _inherit = 'account.move'

    monthly_bill_due_date_from_po = fields.Boolean(
        string='Bill Due Date Auto-filled from PO',
        copy=False,
        default=False,
        readonly=True,
    )
    monthly_budget_plan_id = fields.Many2one(
        'monthly.budget.plan',
        string='Budget Plan',
        compute='_compute_monthly_budget_plan_id',
        store=True,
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

    def _compute_budget_approval_id(self):
        ApprovalReq = self.env['buz.monthly.budget.approval.request'].sudo()
        for rec in self:
            req = ApprovalReq.search([
                ('document_type', '=', 'bill'),
                ('ref_bill_id', '=', rec.id),
            ], limit=1, order='id desc')
            
            # Check PO fallback
            if not req and rec._get_related_purchase_order():
                pos = rec._get_related_purchase_order()
                if pos:
                    req = ApprovalReq.search([
                        ('document_type', '=', 'po'),
                        ('ref_po_id', 'in', pos.ids),
                    ], limit=1, order='id desc')
            rec.buz_budget_approval_id = req

    @api.depends('invoice_date_due', 'invoice_origin', 'purchase_id', 'company_id')
    def _compute_monthly_budget_plan_id(self):
        for move in self:
            if move.move_type not in ('in_invoice', 'in_refund'):
                move.monthly_budget_plan_id = False
                continue
            target_date = move._get_bill_target_date()
            if target_date:
                analytic_totals = move._get_monthly_bill_analytic_totals()
                grouped_totals, _ignored_totals = split_analytic_totals_by_plan(
                    self.env, target_date, move.company_id.id, analytic_totals,
                )
                plan = get_first_plan_from_groups(grouped_totals) or find_active_monthly_plan(
                    self.env, target_date, move.company_id.id,
                    analytic_account_ids=collect_analytic_ids_from_lines(move.invoice_line_ids),
                )
                move.monthly_budget_plan_id = plan.id if plan else False
            else:
                move.monthly_budget_plan_id = False

    @api.model_create_multi
    def create(self, vals_list):
        moves = super().create(vals_list)
        moves._sync_monthly_bill_budget()
        for move in moves:
            source_po = move._get_related_purchase_order()
            if source_po:
                for po in source_po:
                    if po.state in ('purchase', 'done'):
                        po._consume_monthly_analytic_budget()
        return moves

    def write(self, vals):
        if 'invoice_date_due' in vals and not self.env.context.get('skip_monthly_bill_budget_sync'):
            vals = dict(vals)
            vals['monthly_bill_due_date_from_po'] = False
        result = super().write(vals)
        if not self.env.context.get('skip_monthly_bill_budget_sync') and any(key in vals for key in (
            'state',
            'invoice_date_due',
            'invoice_date',
            'date',
            'invoice_line_ids',
            'line_ids',
            'invoice_origin',
            'purchase_id',
        )):
            for move in self:
                move._sync_monthly_bill_budget()

                # Trigger PO to recalculate its unbilled reserved amount
                source_po = move._get_related_purchase_order()
                if source_po:
                    for po in source_po:
                        if po.state in ('purchase', 'done'):
                            po._consume_monthly_analytic_budget()
        # Sync bill due date back to PO and PR when user changes it on the bill
        if 'invoice_date_due' in vals and not self.env.context.get('skip_expected_payment_sync'):
            for move in self:
                move._sync_due_date_to_source_documents()
        # Recompute existing approval requests when bill lines or dates change
        _approval_trigger_fields = {
            'invoice_line_ids', 'line_ids', 'invoice_date_due',
            'invoice_date', 'date',
        }
        if _approval_trigger_fields & set(vals.keys()) and not self.env.context.get('skip_approval_recompute'):
            for move in self:
                if move.move_type in ('in_invoice', 'in_refund'):
                    move._recompute_budget_approval_request()
        return result

    def _sync_due_date_to_source_documents(self):
        """Sync bill invoice_date_due back to PO expected payment and PR expected payment."""
        self.ensure_one()
        if self.move_type not in ('in_invoice', 'in_refund'):
            return
        if not self.invoice_date_due:
            return
        # Sync back to PO
        source_pos = self._get_related_purchase_order()
        for po in source_pos:
            if po.payment_date != self.invoice_date_due:
                po.sudo().with_context(skip_expected_payment_sync=True).write({
                    'payment_date': self.invoice_date_due,
                    'payment_date_manual': self.invoice_date_due,
                })
                # Re-reserve/re-consume PO budget with new date
                if po.state in ('draft', 'sent', 'to approve'):
                    po._reserve_monthly_budget_for_direct_rfq()
                elif po.state in ('purchase', 'done'):
                    po._consume_monthly_analytic_budget()
                # PO will sync to PR via its own _sync_payment_date_bidirectional
                # but since we use skip_expected_payment_sync context, do it here
                source_pr = po._get_source_requisition()
                if source_pr and source_pr.payment_date != self.invoice_date_due:
                    source_pr.sudo().with_context(skip_expected_payment_sync=True).write({
                        'payment_date': self.invoice_date_due,
                        'payment_date_manual': self.invoice_date_due,
                    })
                    if source_pr.state in RESERVED_PR_STATES:
                        source_pr._reserve_monthly_analytic_budget()

    def action_post(self):
        """Post vendor bills without monthly budget enforcement."""
        return super().action_post()

    def button_draft(self):
        """Synchronize monthly budget when a bill is reset to draft."""
        return super().button_draft()

    def unlink(self):
        """Release monthly budget commitments before deleting bills."""
        bills = self.filtered(lambda move: move.move_type in ('in_invoice', 'in_refund'))
        
        # Keep track of related POs to update them AFTER bills are deleted
        pos_to_update = self.env['purchase.order'].browse()
        for move in bills:
            source_po = move._get_related_purchase_order()
            if source_po:
                pos_to_update |= source_po
            move._release_monthly_bill_budget_by_state()
            
        res = super().unlink()
        
        # Trigger PO to recalculate its unbilled reserved amount so the reserved amount comes back
        for po in pos_to_update:
            if po.exists() and po.state in ('purchase', 'done'):
                po._consume_monthly_analytic_budget()
                
        return res

    def _sync_monthly_bill_budget(self):
        """Synchronize bill commitments based on source and current state."""
        for move in self:
            if move.move_type not in ('in_invoice', 'in_refund'):
                continue

            source_po = move._get_related_purchase_order()
            if source_po:
                po_target_date = move._get_purchase_order_target_date(source_po)
                if move.state == 'draft' and po_target_date and (
                    not move.invoice_date_due or move.monthly_bill_due_date_from_po
                ):
                    move.with_context(skip_monthly_bill_budget_sync=True).write({
                        'invoice_date_due': po_target_date,
                        'monthly_bill_due_date_from_po': True,
                    })
                # No longer skipping! PO-linked bills now consume their own portion
                # of the budget, while the PO reserves the unbilled amount.

            if move.state == 'cancel':
                # Cancelled bills must always drop their commitments. Do not rely on
                # the due-date plan lookup: the commitment may sit in another month's
                # plan (or the plan may be closed), which left stale reservations.
                move._release_monthly_bill_commitments_for_document()
                continue

            target_date = move._get_bill_target_date()
            if not target_date:
                continue

            analytic_totals = move._get_monthly_bill_analytic_totals()

            grouped_totals, _ignored_totals = split_analytic_totals_by_plan(
                self.env, target_date, move.company_id.id, analytic_totals,
            )
            if move.state == 'posted':
                move._keep_monthly_bill_usage(target_date, analytic_totals)

            if not grouped_totals:
                continue

            # Draft bills → reserved commitment; Posted bills → used commitment
            if move.state == 'draft':
                for plan, plan_totals in grouped_totals:
                    move._sync_monthly_bill_reservation(plan, plan_totals, target_date)
            elif move.state == 'posted':
                for plan, plan_totals in grouped_totals:
                    move._sync_monthly_bill_usage(plan, plan_totals, target_date)

    def _get_monthly_bill_analytic_totals(self):
        """Budget amount of the bill per analytic account (company currency).

        ``price_subtotal`` is positive on vendor refund lines, but a refund gives
        budget back, so its amounts are negated; otherwise a credit note would
        be booked as extra consumption.
        """
        self.ensure_one()
        BudgetLine = self.env['monthly.budget.line']
        sign = -1.0 if self.move_type == 'in_refund' else 1.0
        analytic_totals = {}
        for line in self.invoice_line_ids:
            for account_id, amount in extract_analytic_amounts(line, BudgetLine):
                analytic_totals[account_id] = analytic_totals.get(account_id, 0.0) + sign * amount
        return analytic_totals

    def _get_related_purchase_order(self):
        """Return the PO(s) linked to this bill, if any."""
        self.ensure_one()
        purchase = getattr(self, 'purchase_id', self.env['purchase.order'].browse())
        if purchase and purchase.exists():
            return purchase

        # Odoo 15+ reliable way to link bill to PO
        if hasattr(self, 'invoice_line_ids') and any(hasattr(line, 'purchase_line_id') for line in self.invoice_line_ids):
            po_lines = self.invoice_line_ids.mapped('purchase_line_id')
            if po_lines:
                return po_lines.mapped('order_id')

        origin = (self.invoice_origin or '').strip()
        if not origin:
            return self.env['purchase.order'].browse()

        # Handle comma-separated origins (e.g. 'PO001, PO002')
        origin_list = [o.strip() for o in origin.split(',') if o.strip()]
        
        return self.env['purchase.order'].sudo().search([
            '|',
            ('name', 'in', origin_list),
            ('requisition_order', 'in', origin_list),
        ])

    def _get_purchase_order_target_date(self, source_po=None):
        """Return the PO's expected payment date for budget alignment."""
        self.ensure_one()
        source_po = source_po or self._get_related_purchase_order()
        if not source_po:
            return False
        # Use the first PO that has a valid date
        for po in source_po:
            date = po.payment_date or (po.date_order.date() if po.date_order else False)
            if date:
                return date
        return False

    def _get_bill_target_date(self):
        """Return the date used to match the bill against a budget plan."""
        self.ensure_one()
        if self.invoice_date_due:
            return self.invoice_date_due

        source_po = self._get_related_purchase_order()
        if source_po:
            return self._get_purchase_order_target_date(source_po)

        return False

    def _get_monthly_bill_budgeted_accounts(self, target_date):
        """Analytic accounts of this bill that have a budget line in any plan
        covering ``target_date``."""
        self.ensure_one()
        BudgetLine = self.env['monthly.budget.line']
        grouped_totals, _ignored_totals = split_analytic_totals_by_plan(
            self.env, target_date, self.company_id.id, self._get_monthly_bill_analytic_totals(),
        )
        return {
            account_id
            for plan, plan_totals in grouped_totals
            for account_id, amount in plan_totals.items()
            if amount and BudgetLine._find_budget_line(
                plan, {'analytic_account_id': account_id}, log_fallback=False)
        }

    def _sync_monthly_bill_reservation(self, plan, analytic_totals, target_date):
        """Keep draft direct bills as reserved commitments (upsert — no duplicate creation)."""
        BudgetLine = self.env['monthly.budget.line']
        engine = self.env['budget.engine']
        Commitment = self.env['budget.commitment'].sudo()
        AnalyticAccount = self.env['account.analytic.account']

        BudgetLine._lock_budget_lines(list(analytic_totals.keys()), plan.id)
        plan._refresh_budget_snapshot(refresh_report=False)

        # Track which analytic accounts were processed so we can release stale ones
        processed_account_ids = set()

        for account_id, amount in analytic_totals.items():
            if not amount:
                continue
            analytic = AnalyticAccount.browse(account_id)
            if not analytic.exists():
                continue
            if not BudgetLine._find_budget_line(plan, {'analytic_account_id': account_id}, log_fallback=False):
                continue

            processed_account_ids.add(account_id)
            note = 'Reserved from Bill %s - %s' % (self.name, analytic.name)

            # Search existing BEFORE any release to avoid duplicate creation
            existing_reserved = Commitment.search([
                ('document_model', '=', self._name),
                ('document_id', '=', self.id),
                ('analytic_account_id', '=', account_id),
                ('budget_source', '=', 'monthly'),
                ('state', '=', 'reserved'),
            ])
            existing_used = Commitment.search([
                ('document_model', '=', self._name),
                ('document_id', '=', self.id),
                ('analytic_account_id', '=', account_id),
                ('budget_source', '=', 'monthly'),
                ('state', '=', 'used'),
            ])
            
            all_existing = existing_reserved | existing_used
            
            if all_existing:
                primary = all_existing[0]
                if primary.amount != amount or primary.date != target_date or primary.state != 'reserved':
                    primary.write({'amount': amount, 'date': target_date, 'state': 'reserved', 'note': note})
                if len(all_existing) > 1:
                    all_existing[1:].action_release()
            else:
                engine.reserve_budget({
                    'budget_source': 'monthly',
                    'document_model': self._name,
                    'document_id': self.id,
                    'amount': amount,
                    'date': target_date,
                    'company_id': self.company_id.id,
                    'analytic_account_id': account_id,
                    'note': note,
                })

        # Release stale commitments for analytics that are no longer on this bill.
        # This runs once per plan, so accounts booked in the other plans of the
        # same month must be kept.
        keep_account_ids = processed_account_ids | self._get_monthly_bill_budgeted_accounts(target_date)
        if self.posted_before:
            # Reset to draft: what it spends stays booked until it is posted again.
            keep_account_ids |= self._get_monthly_bill_spent_accounts()
        stale = Commitment.search([
            ('document_model', '=', self._name),
            ('document_id', '=', self.id),
            ('budget_source', '=', 'monthly'),
            ('state', 'in', ('reserved', 'used')),
            ('analytic_account_id', 'not in', list(keep_account_ids)),
        ])
        if stale:
            stale.action_release()

        plan._refresh_budget_snapshot(refresh_report=True)

    def _sync_monthly_bill_usage(self, plan, analytic_totals, target_date):
        """Keep bills in used state, converting any draft reservation if needed (upsert — no duplicate)."""
        BudgetLine = self.env['monthly.budget.line']
        engine = self.env['budget.engine']
        Commitment = self.env['budget.commitment'].sudo()
        AnalyticAccount = self.env['account.analytic.account']

        BudgetLine._lock_budget_lines(list(analytic_totals.keys()), plan.id)
        plan._refresh_budget_snapshot(refresh_report=False)

        processed_account_ids = set()

        for account_id, amount in analytic_totals.items():
            if not amount:
                continue
            analytic = AnalyticAccount.browse(account_id)
            if not analytic.exists():
                continue
            if not BudgetLine._find_budget_line(plan, {'analytic_account_id': account_id}, log_fallback=False):
                continue

            processed_account_ids.add(account_id)
            note = 'Consumed by Bill %s - %s' % (self.name, analytic.name)

            # Search existing BEFORE any release to avoid duplicate creation
            existing_used = Commitment.search([
                ('document_model', '=', self._name),
                ('document_id', '=', self.id),
                ('analytic_account_id', '=', account_id),
                ('budget_source', '=', 'monthly'),
                ('state', '=', 'used'),
            ])
            existing_reserved = Commitment.search([
                ('document_model', '=', self._name),
                ('document_id', '=', self.id),
                ('analytic_account_id', '=', account_id),
                ('budget_source', '=', 'monthly'),
                ('state', '=', 'reserved'),
            ])
            
            all_existing = existing_used | existing_reserved
            
            if all_existing:
                primary = all_existing[0]
                if primary.amount != amount or primary.date != target_date or primary.state != 'used':
                    primary.write({'amount': amount, 'date': target_date, 'state': 'used', 'note': note})
                if len(all_existing) > 1:
                    all_existing[1:].action_release()
            else:
                engine.consume_budget({
                    'budget_source': 'monthly',
                    'document_model': self._name,
                    'document_id': self.id,
                    'amount': amount,
                    'date': target_date,
                    'company_id': self.company_id.id,
                    'analytic_account_id': account_id,
                    'note': note,
                })

        # Release stale commitments for analytics that are no longer on this bill.
        # What the bill spends outside this plan is booked by another plan, or kept
        # by _keep_monthly_bill_usage().
        keep_account_ids = processed_account_ids | self._get_monthly_bill_spent_accounts()
        stale = Commitment.search([
            ('document_model', '=', self._name),
            ('document_id', '=', self.id),
            ('budget_source', '=', 'monthly'),
            ('state', 'in', ('reserved', 'used')),
            ('analytic_account_id', 'not in', list(keep_account_ids)),
        ])
        if stale:
            stale.action_release()

        plan._refresh_budget_snapshot(refresh_report=True)

    def _get_monthly_bill_spent_accounts(self, analytic_totals=None):
        """Analytic accounts on which this bill spends, or gives back, an amount."""
        self.ensure_one()
        if analytic_totals is None:
            analytic_totals = self._get_monthly_bill_analytic_totals()
        currency = self.company_id.currency_id
        return {
            account_id for account_id, amount in analytic_totals.items()
            if not currency.is_zero(amount)
        }

    def _keep_monthly_bill_usage(self, target_date, analytic_totals):
        """A posted bill never loses its booking while it spends on the analytic.

        Where the due date cannot be booked (closed plan, no plan or no budget
        line) the existing booking is the only record of the expense: it becomes
        'used' on the due date. Analytics no longer on the bill, or netting to
        zero (deposit offset), are released; what moved to another analytic of a
        closed month is recorded there, since no resync would do it later."""
        self.ensure_one()
        Commitment = self.env['budget.commitment'].sudo()
        active = Commitment.search([
            ('document_model', '=', self._name),
            ('document_id', '=', self.id),
            ('budget_source', '=', 'monthly'),
            ('state', 'in', ('reserved', 'used')),
        ], order='id')
        if not active:
            return
        spent = self._get_monthly_bill_spent_accounts(analytic_totals)
        off_bill = active.filtered(lambda c: c.analytic_account_id.id not in spent)
        released = off_bill
        changed = Commitment.browse()
        Impact = self.env['monthly.budget.impact']
        for account_id in spent - self._get_monthly_bill_budgeted_accounts(target_date):
            records = active.filtered(
                lambda c: c.analytic_account_id.id == account_id
            ).sorted(lambda c: (c.state != 'used', c.id))
            analytic = self.env['account.analytic.account'].browse(account_id)
            amount = analytic_totals[account_id]
            vals = {
                'state': 'used', 'date': target_date, 'amount': amount,
                'note': 'Consumed by Bill %s - %s (no open budget on the due date)' % (
                    self.name, analytic.name),
            }
            if not records:
                if off_bill and Impact._budget_line(
                        analytic, target_date, self.company_id, states=('closed',)):
                    changed |= Commitment.create(dict(
                        vals, budget_source='monthly', document_model=self._name,
                        document_id=self.id, analytic_account_id=account_id,
                        company_id=self.company_id.id))
                continue
            kept = records[:1]
            released |= records[1:]
            if (kept.state != 'used' or kept.date != target_date
                    or self.company_id.currency_id.compare_amounts(kept.amount, amount)):
                kept.write(vals)
                changed |= kept
        if released:
            released.action_release()
        if released or changed:
            # Closed plans are not refreshed by the commitment itself.
            self.env['monthly.budget.line'].invalidate_model(
                ['reserved_amount', 'used_amount', 'available_amount'])
            self.env['monthly.budget.report'].schedule_materialized_view_refresh()

    def _release_monthly_bill_budget(self, plan, analytic_totals, target_date):
        BudgetLine = self.env['monthly.budget.line']
        engine = self.env['budget.engine']

        BudgetLine._lock_budget_lines(list(analytic_totals.keys()), plan.id)
        plan._refresh_budget_snapshot(refresh_report=False)

        engine.release_budget({
            'budget_source': 'monthly',
            'document_model': self._name,
            'document_id': self.id,
            'amount': 0,
            'company_id': self.company_id.id,
        })

        plan._refresh_budget_snapshot(refresh_report=True)

    def _release_monthly_bill_commitments_for_document(self, states=('reserved', 'used')):
        """Release the active monthly commitments of this bill (in ``states``), whatever its date/plan."""
        self.ensure_one()
        Commitment = self.env['budget.commitment'].sudo()
        active = Commitment.search([
            ('budget_source', '=', 'monthly'),
            ('document_model', '=', self._name),
            ('document_id', '=', self.id),
            ('state', 'in', list(states)),
        ])
        if not active:
            return
        plans = self.env['monthly.budget.plan'].sudo()
        for commitment in active:
            plans |= self.env['monthly.budget.line'].sudo().search([
                ('analytic_account_id', '=', commitment.analytic_account_id.id),
                ('company_id', '=', commitment.company_id.id),
                ('plan_id.date_from', '<=', commitment.date),
                ('plan_id.date_to', '>=', commitment.date),
            ]).mapped('plan_id')
        active.action_release()
        for plan in plans:
            plan._refresh_budget_snapshot(refresh_report=True)

    def _release_monthly_bill_budget_by_state(self):
        """Release all monthly bill commitments regardless of current amount/state."""
        for move in self:
            target_date = move._get_bill_target_date()
            if not target_date:
                target_date = fields.Date.context_today(move)
            analytic_totals = move._get_monthly_bill_analytic_totals()
            grouped_totals, _ignored_totals = split_analytic_totals_by_plan(
                self.env, target_date, move.company_id.id, analytic_totals,
            )
            if not grouped_totals:
                self.env['budget.engine'].release_budget({
                    'budget_source': 'monthly',
                    'document_model': move._name,
                    'document_id': move.id,
                    'amount': 0,
                    'company_id': move.company_id.id,
                })
                continue

            for plan, plan_totals in grouped_totals:
                move._release_monthly_bill_budget(plan, plan_totals, target_date)

    @api.depends('invoice_line_ids.price_subtotal', 'invoice_line_ids.analytic_distribution', 'invoice_date_due', 'date', 'invoice_date')
    def _compute_monthly_budget_check(self):
        for move in self:
            if move.move_type not in ('in_invoice', 'in_refund'):
                move.monthly_budget_check_result = ''
                move.budget_warning = False
                continue
            move.monthly_budget_check_result = ''
            move.budget_warning = False

    def action_check_monthly_budget(self):
        self.ensure_one()
        return True

    def action_request_monthly_budget_approval(self):
        self.ensure_one()
        return True

    def _check_monthly_analytic_budget_limit(self):
        return True

    def _recompute_budget_approval_request(self):
        """Recompute amounts on existing pending/approved budget approval requests
        when the Bill is modified. Also recompute linked PO and PR requests."""
        self.ensure_one()
        ApprovalReq = self.env['buz.monthly.budget.approval.request'].sudo()

        requests = ApprovalReq.search([
            ('document_type', '=', 'bill'),
            ('ref_bill_id', '=', self.id),
            ('state', 'in', ('pending', 'approved')),
        ])

        source_pos = self._get_related_purchase_order()
        for po in source_pos:
            requests |= ApprovalReq.search([
                ('document_type', '=', 'po'),
                ('ref_po_id', '=', po.id),
                ('state', 'in', ('pending', 'approved')),
            ])
            source_pr = po._get_source_requisition()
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
