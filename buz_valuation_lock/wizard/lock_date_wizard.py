from odoo import fields, models, _
from odoo.exceptions import AccessError

from ..sql import PARAM


class ValuationLockWizard(models.TransientModel):
    _name = "buz.valuation.lock.wizard"
    _description = "Set the Stock Valuation Lock Date"

    current_date = fields.Date(
        "ล็อกอยู่ถึงวันที่", readonly=True,
        default=lambda self: self.env["buz.valuation.lock"]._lock_date())
    new_date = fields.Date(
        "ล็อกใหม่ถึงวันที่",
        default=lambda self: self.env["buz.valuation.lock"]._lock_date(),
        help="วันสุดท้ายของเดือน เว้นว่างเพื่อยกเลิกการล็อก")

    def action_apply(self):
        self.ensure_one()
        if not self.env.user.has_group("buz_valuation_lock.group_lock_manager"):
            raise AccessError(_("เฉพาะผู้ดูแลล็อกวันที่สต็อกเท่านั้นที่เปลี่ยนวันล็อกได้"))
        self.env["ir.config_parameter"].sudo().set_param(
            PARAM, fields.Date.to_string(self.new_date) if self.new_date else False)
        return {"type": "ir.actions.client", "tag": "reload"}
