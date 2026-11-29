from datetime import datetime

import pytz

from odoo import api, fields, models, _
from odoo.exceptions import UserError

from ..sql import BYPASS_SETTING, PARAM, TIMEZONE

BYPASS_GROUP = "buz_valuation_lock.group_lock_bypass"
MAX_LINES = 10


class ValuationLock(models.AbstractModel):
    """The checks users meet, with a message that says what to do.

    Database triggers (sql.py) enforce the same behind the ORM's back.
    """

    _name = "buz.valuation.lock"
    _description = "Stock Valuation Date Lock"

    @api.model
    def _lock_date(self):
        value = self.env["ir.config_parameter"].sudo().get_param(PARAM)
        return fields.Date.to_date(value.strip()) if value else False

    @api.model
    def _local_day(self, value):
        """Calendar day in Thailand of a UTC datetime; a date stays itself."""
        if isinstance(value, str):
            value = (fields.Date.to_date(value) if len(value) == 10
                     else fields.Datetime.to_datetime(value))
        if isinstance(value, datetime):
            return pytz.utc.localize(value).astimezone(
                pytz.timezone(TIMEZONE)).date()
        return value

    @api.model
    def _is_locked(self, value):
        lock = self._lock_date()
        return bool(lock and value and self._local_day(value) <= lock)

    @api.model
    def _is_new(self, record):
        """Created by this very transaction: not part of a closed month yet."""
        return record.create_date == self.env.cr.now()

    @api.model
    def _guard(self, entries):
        """``entries``: (label, date or datetime) of everything being touched.

        Raises when one of them lies in the locked period, unless the user may
        pass the lock; that use is recorded.
        """
        if not self._lock_date():
            return
        locked = [(label, value) for label, value in entries
                  if self._is_locked(value)]
        if not locked:
            return
        lines = ["• %s (%s)" % (
            label, self._local_day(value).strftime("%d/%m/%Y"))
            for label, value in dict(locked).items()]
        text = "\n".join(lines[:MAX_LINES])
        if len(lines) > MAX_LINES:
            text += "\n" + _("... และอีก %s รายการ", len(lines) - MAX_LINES)
        if self.env.user.has_group(BYPASS_GROUP):
            # lets the triggers through until the end of this transaction
            self.env.cr.execute("SELECT set_config(%s, 'on', true)", [BYPASS_SETTING])
            self.env["buz.valuation.lock.log"].sudo()._log_bypass(text)
            return
        raise UserError(_(
            "ช่วงถึงวันที่ %s ถูกล็อกหลังคำนวณต้นทุนแล้ว สร้าง แก้ หรือย้ายวันที่"
            "ของรายการในช่วงนี้ไม่ได้\n%s\n\nกรุณาใช้วันที่หลังช่วงล็อก "
            "หรือติดต่อผู้ดูแลล็อกวันที่สต็อก",
            self._lock_date().strftime("%d/%m/%Y"), text))
