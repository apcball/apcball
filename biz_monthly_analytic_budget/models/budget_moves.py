# -*- coding: utf-8 -*-
"""
Keep reservations in step when an expected payment date moves.

* A date moved by a recomputation (order date, vendor, request date; also from
  the API or an import) is processed like a date written by a user.
* When a document moves to a month without a plan / budget line, the reservation
  it left in the old month is released.

Nothing here runs unless a write really changes a date: old data is not touched.
"""
from odoo import api, fields, models

from .budget_utils import (
    BILL_TRIGGERS, BILL_TYPES, DATE_FIELD, PO_TRIGGERS, PR_TRIGGERS,
    RESERVED_PR_STATES, SETTLING_KEY,
)

# Set while the outermost write() runs, so synced documents are not processed twice.
MOVE_KEY = 'monthly_budget_move_root'
CANCELLED = ('cancel', 'cancelled')
BOUGHT_STATES = ('to approve', 'purchase', 'done')


def _month(value):
    return (value.year, value.month) if value else False


class MonthlyBudgetMoves(models.AbstractModel):
    _name = 'monthly.budget.moves'
    _description = 'Monthly Budget Reservation Moves'

    @api.model
    def _snapshot(self, records):
        """``[(record, old date, [(linked document, old date)])]`` before a write."""
        Impact = self.env['monthly.budget.impact']
        result = []
        for record in records:
            if record._name == 'account.move' and record.move_type not in BILL_TYPES:
                continue
            moving, _linked = Impact._document_group(record)
            result.append((
                record, record[DATE_FIELD[record._name]],
                [(doc, doc[DATE_FIELD[doc._name]]) for doc in moving],
            ))
        return result

    @api.model
    def _apply(self, snapshot, handled):
        """``handled``: the write already carried the date, so the model synced it."""
        for record, old_date, documents in snapshot:
            if not handled and record[DATE_FIELD[record._name]] != old_date:
                record._follow_payment_date_change()
            for document, document_date in documents:
                if _month(document[DATE_FIELD[document._name]]) != _month(document_date):
                    self._release_left_behind(document)

    @api.model
    def _still_used_by_orders(self, requisition, analytic):
        """Another order of the PR still pays in a month budgeting ``analytic``."""
        Impact = self.env['monthly.budget.impact']
        for order in Impact._requisition_orders(requisition):
            if order.state in CANCELLED or not order.payment_date:
                continue
            uses = any(
                str(analytic.id) in key.split(',')
                for line in order.order_line
                for key in (line.analytic_distribution or {})
            )
            if uses and Impact._budget_line(analytic, order.payment_date, order.company_id):
                return True
        return False

    @api.model
    def _still_shows_bought_orders(self, document, commitment):
        """A reservation in a month that cannot be booked, of a document with
        bought orders: it was trimmed to what it still shows when they were booked."""
        if document._name == 'employee.purchase.requisition':
            bought = bool(document._get_linked_confirmed_pos())
        else:
            bought = (document._name == 'purchase.order'
                      and document.state in BOUGHT_STATES)
        return bought and not self.env['monthly.budget.impact']._budget_line(
            commitment.analytic_account_id, commitment.date, commitment.company_id)

    @api.model
    def _release_left_behind(self, document):
        """Release reservations of ``document`` that cannot follow it to its month."""
        target = document[DATE_FIELD[document._name]]
        if not target or document.state in CANCELLED:
            return
        # A bill that was posted before keeps its booking until it is posted again.
        if document._name == 'account.move' and (
                document.state != 'draft' or document.posted_before):
            return
        Impact = self.env['monthly.budget.impact']
        commitments = self.env['budget.commitment'].sudo().search([
            ('document_model', '=', document._name),
            ('document_id', '=', document.id),
            ('budget_source', '=', 'monthly'),
            ('state', '=', 'reserved'),
        ])
        left = commitments.filtered(
            lambda c: c.analytic_account_id and _month(c.date) != _month(target)
            and not Impact._budget_line(c.analytic_account_id, target, c.company_id))
        if document._name == 'employee.purchase.requisition':
            left = left.filtered(lambda c: not self._still_used_by_orders(
                document, c.analytic_account_id))
        if left:
            left = left.filtered(lambda c: not self._still_shows_bought_orders(document, c))
        if left:
            left.action_release()


class PurchaseOrder(models.Model):
    _inherit = 'purchase.order'

    # A manual date belongs to one order; a duplicate computes its own.
    payment_date = fields.Date(copy=False)

    def _get_auto_payment_date(self):
        # Without a payment term the base method returns a datetime, which never
        # equals the date field and locked every such order as "manual".
        return fields.Date.to_date(super()._get_auto_payment_date())

    def _follow_payment_date_change(self):
        self.ensure_one()
        # Reservation bookkeeping of a write the user was allowed to make; it must
        # not require budget access rights. The author stays the current user.
        order = self.sudo()
        order._reserve_monthly_budget_for_direct_rfq()
        if order.state in ('purchase', 'done'):
            order._consume_monthly_analytic_budget()
        if order.state != 'cancel' and not self.env.context.get('skip_expected_payment_sync'):
            order._sync_payment_date_bidirectional()
        else:
            order._sync_linked_vendor_bills()
        order._recompute_budget_approval_request()

    def write(self, vals):
        if self.env.context.get(MOVE_KEY) or not PO_TRIGGERS.intersection(vals):
            return super().write(vals)
        records = self.with_context(**{MOVE_KEY: True})
        Moves = records.env['monthly.budget.moves']
        snapshot = Moves._snapshot(records)
        result = super(PurchaseOrder, records).write(vals)
        Moves._apply(snapshot, bool({'payment_date', 'payment_date_manual'} & set(vals)))
        return result


class EmployeePurchaseRequisition(models.Model):
    _inherit = 'employee.purchase.requisition'

    payment_date = fields.Date(copy=False)

    def _follow_payment_date_change(self):
        self.ensure_one()
        requisition = self.sudo()
        if requisition.state in RESERVED_PR_STATES:
            # The sync below settles the orders once they have followed.
            requisition.with_context(**{SETTLING_KEY: requisition.state not in CANCELLED}
                                     )._reserve_monthly_analytic_budget()
        if requisition.state not in CANCELLED:
            requisition._sync_payment_date_to_linked_documents()
        requisition._recompute_budget_approval_request()

    def write(self, vals):
        if self.env.context.get(MOVE_KEY) or not PR_TRIGGERS.intersection(vals):
            return super().write(vals)
        records = self.with_context(**{MOVE_KEY: True})
        Moves = records.env['monthly.budget.moves']
        snapshot = Moves._snapshot(records)
        result = super(EmployeePurchaseRequisition, records).write(vals)
        Moves._apply(snapshot, 'payment_date' in vals)
        return result


class RequisitionOrder(models.Model):
    _inherit = 'requisition.order'

    def write(self, vals):
        # A line vendor changed outside the PR form also moves the PR date.
        if self.env.context.get(MOVE_KEY) or 'partner_id' not in vals:
            return super().write(vals)
        lines = self.with_context(**{MOVE_KEY: True})
        Moves = lines.env['monthly.budget.moves']
        snapshot = Moves._snapshot(lines.mapped('requisition_product_id'))
        result = super(RequisitionOrder, lines).write(vals)
        Moves._apply(snapshot, False)
        return result


class AccountMove(models.Model):
    _inherit = 'account.move'

    def write(self, vals):
        if self.env.context.get(MOVE_KEY) or not BILL_TRIGGERS.intersection(vals):
            return super().write(vals)
        records = self.with_context(**{MOVE_KEY: True})
        Moves = records.env['monthly.budget.moves']
        snapshot = Moves._snapshot(records)
        result = super(AccountMove, records).write(vals)
        # The bill model syncs its own commitments and the source documents.
        Moves._apply(snapshot, True)
        return result


class ApprovalValidity(models.AbstractModel):
    _name = 'monthly.budget.approval.validity'
    _description = 'Monthly Budget Approval Validity'

    buz_budget_approval_valid = fields.Boolean(
        string='Budget Approval Valid',
        compute='_compute_buz_budget_approval_valid',
    )

    def _monthly_budget_has_valid_approval(self, include_source=False):
        """An approved request covering the current payment month.

        ``include_source`` also accepts the request of the source PR (display only:
        the PO budget check uses the PO's own requests)."""
        self.ensure_one()
        Request = self.env['buz.monthly.budget.approval.request'].sudo()
        if self._name == 'purchase.order':
            requests = Request.search([
                ('document_type', '=', 'po'), ('ref_po_id', '=', self.id),
                ('state', '=', 'approved')])
            if any(r._covers_document(self) for r in requests):
                return True
            source = include_source and self._get_source_requisition()
            return bool(source) and any(
                r._covers_document(source, self.payment_date)
                for r in Request.search([
                    ('document_type', '=', 'pr'), ('ref_pr_id', '=', source.id),
                    ('state', '=', 'approved')]))
        requests = Request.search([
            ('document_type', '=', 'pr'), ('ref_pr_id', '=', self.id),
            ('state', '=', 'approved')])
        return any(r._covers_document(self) for r in requests)

    @api.depends('state', 'payment_date')
    def _compute_buz_budget_approval_valid(self):
        for record in self:
            saved = record._origin
            record.buz_budget_approval_valid = bool(
                saved.id and saved._monthly_budget_has_valid_approval())


class PurchaseOrderValidity(models.Model):
    _name = 'purchase.order'
    _inherit = ['purchase.order', 'monthly.budget.approval.validity']


class RequisitionValidity(models.Model):
    _name = 'employee.purchase.requisition'
    _inherit = ['employee.purchase.requisition', 'monthly.budget.approval.validity']
