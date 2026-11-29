from odoo import api, fields, models

LINE_FROZEN = ("quantity", "location_id", "location_dest_id", "lot_id", "product_id",
               "product_uom_id")


def _entries(lock, records, vals, label):
    """Dates touched by writing ``vals`` on moves or move lines that are done."""
    entries = []
    for record in records:
        state = vals.get("state", record.state)
        date = (fields.Datetime.to_datetime(vals["date"]) if "date" in vals
                else record.date)
        moved = "date" in vals and date != record.date
        if state == "done" and (record.state != "done" or moved):
            entries.append((label(record) + " (วันที่ใหม่)", date))
        if record.state == "done" and not lock._is_new(record) and (
                moved or state != "done"):
            entries.append((label(record), record.date))
    return entries


class StockMove(models.Model):
    _inherit = "stock.move"

    def _lock_label(self):
        return self.reference or self.name

    def write(self, vals):
        Lock = self.env["buz.valuation.lock"]
        if ("date" in vals or "state" in vals) and Lock._lock_date():
            Lock._guard(_entries(Lock, self, vals, StockMove._lock_label))
        return super().write(vals)


class StockMoveLine(models.Model):
    _inherit = "stock.move.line"

    def _lock_label(self):
        return self.reference or self.product_id.display_name

    def write(self, vals):
        Lock = self.env["buz.valuation.lock"]
        keys = set(vals) & set(LINE_FROZEN + ("date",))
        if keys and Lock._lock_date():
            entries = _entries(Lock, self, vals, StockMoveLine._lock_label)
            for line in self:
                if line.state != "done" or Lock._is_new(line):
                    continue
                for name in set(vals) & set(LINE_FROZEN):
                    value = line[name]
                    if name != "quantity":
                        value = value.id
                    if value != vals[name]:
                        entries.append((StockMoveLine._lock_label(line), line.date))
            Lock._guard(entries)
        return super().write(vals)
