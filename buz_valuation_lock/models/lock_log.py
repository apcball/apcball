from odoo import api, fields, models

from ..sql import install_sql


class ValuationLockLog(models.Model):
    _name = "buz.valuation.lock.log"
    _description = "Stock Valuation Lock History"
    _order = "id desc"

    user_id = fields.Many2one("res.users", "ผู้ทำ", required=True, readonly=True)
    action = fields.Selection(
        [("set", "เปลี่ยนวันล็อก"), ("bypass", "ข้ามล็อก")],
        "รายการ", required=True, readonly=True)
    old_date = fields.Char("วันล็อกเดิม", readonly=True)
    new_date = fields.Char("วันล็อกใหม่", readonly=True)
    note = fields.Text("รายละเอียด", readonly=True)

    def init(self):
        # (re)installed on every upgrade of the module
        self.env.cr.execute(install_sql())

    @api.model
    def _log_change(self, old, new):
        self.create({"user_id": self.env.uid, "action": "set",
                     "old_date": old or False, "new_date": new or False})

    @api.model
    def _log_bypass(self, note):
        lock = self.env["buz.valuation.lock"]._lock_date()
        self.create({"user_id": self.env.uid, "action": "bypass",
                     "new_date": lock and str(lock), "note": note})
