from odoo import fields, models


class StockValuationLayer(models.Model):
    _inherit = 'stock.valuation.layer'

    product_default_code = fields.Char(related='product_id.default_code', string='Internal Reference')
