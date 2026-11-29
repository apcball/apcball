from odoo import fields, models


class StockPicking(models.Model):
    _inherit = "stock.picking"

    def write(self, vals):
        Lock = self.env["buz.valuation.lock"]
        if "date_done" in vals and Lock._lock_date():
            new = fields.Datetime.to_datetime(vals["date_done"])
            entries = []
            for picking in self.filtered(lambda p: p.state == "done"):
                if new == picking.date_done:
                    continue
                entries.append((picking.name + " (วันที่ใหม่)", new))
                if not Lock._is_new(picking):
                    entries.append((picking.name, picking.date_done))
            Lock._guard(entries)
        return super().write(vals)


class MrpProduction(models.Model):
    _inherit = "mrp.production"

    def write(self, vals):
        Lock = self.env["buz.valuation.lock"]
        if "date_finished" in vals and Lock._lock_date():
            new = fields.Datetime.to_datetime(vals["date_finished"])
            entries = []
            for order in self.filtered(lambda o: o.state == "done"):
                if new == order.date_finished:
                    continue
                entries.append((order.name + " (วันที่ใหม่)", new))
                if not Lock._is_new(order):
                    entries.append((order.name, order.date_finished))
            Lock._guard(entries)
        return super().write(vals)


class StockLandedCost(models.Model):
    _inherit = "stock.landed.cost"

    def write(self, vals):
        Lock = self.env["buz.valuation.lock"]
        if "date" in vals and Lock._lock_date():
            new = fields.Date.to_date(vals["date"])
            entries = []
            for cost in self.filtered(lambda c: c.state == "done"):
                if new != cost.date:
                    entries += [(cost.name + " (วันที่ใหม่)", new),
                                (cost.name, cost.date)]
            Lock._guard(entries)
        return super().write(vals)

    def button_validate(self):
        self.env["buz.valuation.lock"]._guard(
            [("Landed Cost %s" % cost.name, cost.date) for cost in self])
        return super().button_validate()
