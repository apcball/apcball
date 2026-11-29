from datetime import timedelta

from odoo import api, fields, models, _
from odoo.exceptions import AccessError, ValidationError

from ..sql import PARAM

MANAGER_GROUP = "buz_valuation_lock.group_lock_manager"


class IrConfigParameter(models.Model):
    _inherit = "ir.config_parameter"

    @api.model
    def _check_lock_change(self, value):
        user = self.env.user
        if not (user._is_superuser() or user.has_group(MANAGER_GROUP)):
            raise AccessError(_("เฉพาะผู้ดูแลล็อกวันที่สต็อกเท่านั้นที่เปลี่ยนวันล็อกได้"))
        value = (value or "").strip()
        if not value:
            return ""
        try:
            day = fields.Date.to_date(value) if len(value) == 10 else None
        except ValueError:
            day = None
        if not day:
            raise ValidationError(_("วันล็อกต้องเป็นรูปแบบ ปปปป-ดด-วว เช่น 2026-04-30"))
        if (day + timedelta(days=1)).day != 1:
            raise ValidationError(_("วันล็อกต้องเป็นวันสุดท้ายของเดือน"))
        return value

    @api.model_create_multi
    def create(self, vals_list):
        for vals in vals_list:
            if vals.get("key") == PARAM:
                vals["value"] = self._check_lock_change(vals.get("value"))
                self.env["buz.valuation.lock.log"].sudo()._log_change(
                    False, vals["value"])
        return super().create(vals_list)

    def write(self, vals):
        for record in self:
            if PARAM not in (record.key, vals.get("key")):
                continue
            if vals.get("key", record.key) != PARAM:
                new = self._check_lock_change("")
            else:
                new = self._check_lock_change(vals.get("value", record.value))
                if "value" in vals:
                    vals = dict(vals, value=new)
            old = record.value if record.key == PARAM else False
            if old != new:
                self.env["buz.valuation.lock.log"].sudo()._log_change(old, new)
        return super().write(vals)

    def unlink(self):
        for record in self.filtered(lambda r: r.key == PARAM):
            self._check_lock_change("")
            self.env["buz.valuation.lock.log"].sudo()._log_change(record.value, False)
        return super().unlink()
