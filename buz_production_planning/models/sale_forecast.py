# pylint: disable=prefer-env-translation  # Odoo 17 has no env._ (that is Odoo 18 API)
# pylint: disable=protected-access  # standard ORM helpers (_get_default_team_id) and own record checks
from odoo import _, api, fields, models
from odoo.exceptions import UserError


def month_first(day):
    """Any date -> first day of its month (None stays None)."""
    return day.replace(day=1) if day else day


class SaleForecast(models.Model):
    _name = 'buz.sale.forecast'
    _description = 'Sale Forecast'
    _inherit = ['mail.thread', 'mail.activity.mixin']
    _check_company_auto = True
    _order = 'id desc'

    name = fields.Char(
        required=True, copy=False, readonly=True, default=lambda self: _("New"), tracking=True)
    company_id = fields.Many2one(
        'res.company', required=True, index=True, default=lambda self: self.env.company)
    user_id = fields.Many2one(
        'res.users', string="Salesperson", required=True, index=True, tracking=True,
        default=lambda self: self.env.user)
    team_id = fields.Many2one(
        'crm.team', string="Sales Team", check_company=True, tracking=True,
        default=lambda self: self.env['crm.team']._get_default_team_id())
    partner_id = fields.Many2one(
        'res.partner', string="Customer", tracking=True,
        help="Optional. For information only: the plan uses the total per product and month.")
    state = fields.Selection([
        ('draft', "Draft"),
        ('confirmed', "Confirmed"),
        ('cancel', "Cancelled"),
    ], default='draft', required=True, copy=False, tracking=True,
        help="Only confirmed forecasts are used by production planning.")
    note = fields.Text()
    line_ids = fields.One2many('buz.sale.forecast.line', 'forecast_id', string="Lines", copy=True)
    total_qty = fields.Float(compute='_compute_total_qty', digits='Product Unit of Measure')

    @api.depends('line_ids.qty')
    def _compute_total_qty(self):
        for rec in self:
            rec.total_qty = sum(rec.line_ids.mapped('qty'))

    @api.model_create_multi
    def create(self, vals_list):
        for vals in vals_list:
            if not vals.get('name') or vals['name'] == _("New"):
                company = self.env['res.company'].browse(vals.get('company_id')) or self.env.company
                vals['name'] = self.env['ir.sequence'].with_company(company).next_by_code(
                    'buz.sale.forecast') or _("New")
        return super().create(vals_list)

    @api.ondelete(at_uninstall=False)
    def _unlink_except_confirmed(self):
        if any(rec.state == 'confirmed' for rec in self):
            raise UserError(_("Reset a confirmed sale forecast to draft or cancel it before deleting."))

    def action_confirm(self):
        for rec in self:
            if rec.state != 'draft':
                continue
            if not rec.line_ids.filtered(lambda line: line.qty > 0):
                raise UserError(_("Sale forecast %s has no quantity to confirm.", rec.name))
        self.filtered(lambda rec: rec.state == 'draft').write({'state': 'confirmed'})

    def action_draft(self):
        self.write({'state': 'draft'})

    def action_cancel(self):
        self.write({'state': 'cancel'})


class SaleForecastLine(models.Model):
    _name = 'buz.sale.forecast.line'
    _description = 'Sale Forecast Line'
    _check_company_auto = True
    _order = 'month, forecast_id, id'

    forecast_id = fields.Many2one(
        'buz.sale.forecast', required=True, index=True, ondelete='cascade')
    company_id = fields.Many2one(
        related='forecast_id.company_id', store=True, index=True, readonly=True)
    state = fields.Selection(related='forecast_id.state', store=True, index=True)
    user_id = fields.Many2one(related='forecast_id.user_id', store=True, string="Salesperson")
    partner_id = fields.Many2one(related='forecast_id.partner_id', store=True, string="Customer")
    product_id = fields.Many2one(
        'product.product', required=True, index=True, check_company=True,
        domain="[('detailed_type', '=', 'product')]")
    product_uom_id = fields.Many2one(related='product_id.uom_id', string="Unit")
    month = fields.Date(
        required=True, index=True, default=lambda self: month_first(fields.Date.context_today(self)),
        help="Month of the expected sales. Any day can be picked; it is stored as the 1st. "
             "Planning spreads the quantity evenly over the days of the month.")
    qty = fields.Float(string="Quantity", digits='Product Unit of Measure', required=True)
    note = fields.Char()

    _sql_constraints = [
        ('qty_nonneg', 'check(qty >= 0)', "Forecast quantity cannot be negative."),
    ]

    @api.model_create_multi
    def create(self, vals_list):
        for vals in vals_list:
            if vals.get('month'):
                vals['month'] = month_first(fields.Date.to_date(vals['month']))
        lines = super().create(vals_list)
        lines._check_editable()
        return lines

    def write(self, vals):
        self._check_editable()
        if vals.get('month'):
            vals['month'] = month_first(fields.Date.to_date(vals['month']))
        return super().write(vals)

    @api.ondelete(at_uninstall=False)
    def _unlink_except_confirmed(self):
        if any(line.forecast_id.state == 'confirmed' for line in self):
            raise UserError(_("Only draft sale forecasts can be changed. Reset it to draft first."))

    def _check_editable(self):
        if any(line.forecast_id.state != 'draft' for line in self):
            raise UserError(_("Only draft sale forecasts can be changed. Reset it to draft first."))
