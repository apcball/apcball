from odoo import api, fields, models

FROZEN = ("quantity", "value", "unit_cost")


class StockValuationLayer(models.Model):
    _inherit = "stock.valuation.layer"

    @api.model_create_multi
    def create(self, vals_list):
        if self.env["buz.valuation.lock"]._lock_date():
            vals_list = [self._lock_check_new(dict(vals)) for vals in vals_list]
        return super().create(vals_list)

    @api.model
    def _lock_new_date(self, vals):
        """The accounting date the new layer is going to get."""
        if vals.get("accounting_date"):
            return fields.Datetime.to_datetime(vals["accounting_date"])
        if vals.get("stock_landed_cost_id"):
            cost = self.env["stock.landed.cost"].sudo().browse(
                vals["stock_landed_cost_id"])
            if cost.date:
                return cost.date
        elif vals.get("stock_move_id"):
            move = self.env["stock.move"].sudo().browse(vals["stock_move_id"])
            if move.date:
                return move.date
        return fields.Datetime.now()

    @api.model
    def _lock_is_negative_stock_correction(self, vals):
        """The row Odoo's vacuum adds to an old issue when new stock arrives."""
        if (vals.get("quantity") or vals.get("stock_landed_cost_id")
                or vals.get("account_move_line_id")
                or not vals.get("stock_valuation_layer_id")):
            return False
        issue = self.sudo().browse(vals["stock_valuation_layer_id"])
        return (issue.quantity < 0
                and issue.stock_move_id.id == vals.get("stock_move_id"))

    @api.model
    def _lock_check_new(self, vals):
        Lock = self.env["buz.valuation.lock"]
        date = self._lock_new_date(vals)
        if not Lock._is_locked(date) or self._lock_is_negative_stock_correction(vals):
            return vals
        # A vendor bill that differs from an old receipt: the difference belongs
        # to the bill's month, which must itself be open.
        if (vals.get("account_move_line_id") and not vals.get("quantity")
                and not vals.get("stock_landed_cost_id")
                and not vals.get("accounting_date")):
            line = self.env["account.move.line"].sudo().browse(
                vals["account_move_line_id"])
            date = line.date or fields.Date.context_today(self)
            vals["accounting_date"] = fields.Datetime.to_datetime(date)
        product = self.env["product.product"].sudo().browse(vals.get("product_id"))
        Lock._guard([("มูลค่าสต็อกของ %s" % product.display_name, date)])
        return vals

    def write(self, vals):
        Lock = self.env["buz.valuation.lock"]
        keys = set(vals) & set(FROZEN + ("accounting_date",))
        if keys and Lock._lock_date():
            entries = []
            for layer in self:
                old = layer.accounting_date or layer.create_date
                new = fields.Datetime.to_datetime(
                    vals.get("accounting_date", layer.accounting_date))
                moved = ("accounting_date" in vals
                         and new != layer.accounting_date)
                altered = any(
                    name in vals and layer[name] != vals[name] for name in FROZEN)
                label = "มูลค่าสต็อก %s" % (
                    layer.stock_move_id.reference or layer.description or layer.id)
                if moved:
                    entries.append((label + " (วันที่ใหม่)", new or layer.create_date))
                if (moved or altered) and not Lock._is_new(layer):
                    entries.append((label, old))
            Lock._guard(entries)
        return super().write(vals)

    @api.ondelete(at_uninstall=False)
    def _unlink_except_locked(self):
        Lock = self.env["buz.valuation.lock"]
        Lock._guard([
            ("ลบมูลค่าสต็อก %s" % (
                layer.stock_move_id.reference or layer.description or layer.id),
             layer.accounting_date or layer.create_date)
            for layer in self if not Lock._is_new(layer)])
