"""The Excel workbook accounting reviews before a month is applied."""
import re
from collections import Counter, defaultdict
from decimal import Decimal

from openpyxl import Workbook

from fifo_replay.model import apply_month, bangkok_day, month_of

ZERO = Decimal(0)
# review order inside a month: upstream warehouses first (spec section 3.1)
WAREHOUSE_ORDER = (
    "TS01", "RM01", "RM02", "RM03", "RM11", "RM-NI", "PD01", "FG10", "FG20", "FG30",
    "FG40", "FG50", "FG60", "ST01", "ST02", "OT01")
NO_WAREHOUSE = "(ไม่มีคลัง)"
ROWS_PER_SHEET = 1_000_000
_NEED = re.compile(r"need ([-\d.]+), available ([-\d.]+)")


def _number(value):
    return float(value)


def write_report(path, month, layers, result, names):
    """Write the workbook for ``month``: changes in it, state at its end."""
    products = names.get("product", {})
    warehouses = names.get("warehouse", {})

    def product(pid):
        return products.get(pid) or "id %s" % pid

    def warehouse(wid):
        return NO_WAREHOUSE if wid is None else warehouses.get(wid) or "id %s" % wid

    def excluded(pid, when):
        since = result.blocked.get(pid)
        return since is not None and when >= since

    stopped_now = {p: m for p, m in result.blocked.items() if m <= month}
    # (wh, product) -> qty, old closing, new closing, old COGS, new COGS
    figures = defaultdict(lambda: [ZERO] * 5)
    blocked_in = defaultdict(set)
    changes = []
    for layer in sorted(layers, key=lambda l: l.id):
        when = month_of(layer.acc)
        if when > month:
            continue
        if layer.product_id in stopped_now:
            blocked_in[layer.wh_id].add(layer.product_id)
        new = result.values.get(layer.id)
        if new is None or excluded(layer.product_id, when):
            continue
        applies = apply_month(result, layer)
        if applies > month:  # a later month writes it: the stored value still holds
            new = layer.value
        row = figures[(layer.wh_id, layer.product_id)]
        row[0] += layer.qty
        row[1] += layer.value
        row[2] += new
        if when == month and layer.qty < 0:
            row[3] += layer.value
            row[4] += new
        if applies == month and new != layer.value:
            changes.append([
                layer.id, product(layer.product_id), warehouse(layer.wh_id), when,
                _number(layer.value), _number(new), _number(new - layer.value)])
    for row in result.inserts:
        when = month_of(row.acc)
        if row.month > month or excluded(row.product_id, when):
            continue
        figures[(row.wh_id, row.product_id)][2] += row.value
        if row.month == month:
            changes.append([
                "ใหม่ (LC %s)" % row.lc_id, product(row.product_id), warehouse(row.wh_id),
                when, 0.0, _number(row.value), _number(row.value)])

    def order(wid):
        code = warehouse(wid)
        rank = (WAREHOUSE_ORDER.index(code) if code in WAREHOUSE_ORDER
                else len(WAREHOUSE_ORDER) + (wid is None))
        return rank, code

    shown = sorted({wid for wid, _ in figures} | set(blocked_in), key=order)
    book = Workbook(write_only=True)

    summary = book.create_sheet("สรุป")
    summary.append(["คลัง", "COGS เดิม", "COGS ใหม่", "ส่วนต่าง COGS",
                    "คงเหลือเดิม", "คงเหลือใหม่", "สินค้าถูกหยุด"])
    totals = [ZERO] * 4
    for wid in shown:
        sums = [ZERO] * 5
        for (owner, _), row in figures.items():
            if owner == wid:
                sums = [a + b for a, b in zip(sums, row)]
        line = [sums[3], sums[4], sums[1], sums[2]]
        totals = [a + b for a, b in zip(totals, line)]
        summary.append([
            warehouse(wid), _number(line[0]), _number(line[1]),
            _number(line[1] - line[0]), _number(line[2]), _number(line[3]),
            len(blocked_in.get(wid, ()))])
    summary.append([
        "รวม", _number(totals[0]), _number(totals[1]), _number(totals[1] - totals[0]),
        _number(totals[2]), _number(totals[3]), len(stopped_now)])

    for wid in shown:
        sheet = book.create_sheet(warehouse(wid)[:31])
        sheet.append(["สินค้า", "จำนวนคงเหลือ", "คงเหลือเดิม", "คงเหลือใหม่", "ส่วนต่าง",
                      "COGS เดิม", "COGS ใหม่"])
        for pid in sorted((p for owner, p in figures if owner == wid), key=product):
            qty, old, new, old_cogs, new_cogs = figures[(wid, pid)]
            sheet.append([product(pid)] + [_number(v) for v in (
                qty, old, new, new - old, old_cogs, new_cogs)])

    by_id = {layer.id: layer for layer in layers}
    receipts = defaultdict(list)
    for layer in layers:
        if layer.qty > 0:
            receipts[(layer.product_id, layer.wh_id)].append(layer)
    issues = [i for i in result.issues if i.month <= month]

    shortage = book.create_sheet("ติดลบ")
    shortage.append(["สินค้า", "คลัง", "วันที่", "เอกสาร", "จำนวนที่ขาด",
                     "วันที่รับถัดไป", "ใบรับถัดไป"])
    for issue in issues:
        if issue.code != "shortage":
            continue
        layer = by_id[issue.layer_id]
        need = _NEED.search(issue.detail)
        later = sorted(
            (r for r in receipts[(layer.product_id, layer.wh_id)] if r.acc > layer.acc),
            key=lambda r: (r.acc, r.id))
        shortage.append([
            product(issue.product_id), warehouse(issue.wh_id), bangkok_day(layer.acc),
            layer.ref,
            _number(Decimal(need[1]) - Decimal(need[2])) if need else None,
            bangkok_day(later[0].acc) if later else None,
            later[0].ref if later else None])

    stopped = book.create_sheet("ถูกหยุด")
    stopped.append(["สินค้า", "หยุดตั้งแต่เดือน", "สาเหตุ"])
    for pid, since in sorted(stopped_now.items(), key=lambda kv: (kv[1], product(kv[0]))):
        causes = Counter(i.code for i in result.issues if i.product_id == pid)
        stopped.append([product(pid), since, ", ".join(sorted(causes))])

    review = book.create_sheet("ให้บัญชีตรวจ")
    review.append(["รหัส", "สินค้า", "คลัง", "เดือน", "layer", "เอกสาร", "มูลค่า",
                   "รายละเอียด"])
    for layer in layers:
        if (layer.kind == "root" and layer.src_usage == "customer"
                and month_of(layer.acc) == month):
            review.append([
                "customer_return_no_origin", product(layer.product_id),
                warehouse(layer.wh_id), month, layer.id, layer.ref,
                _number(layer.value), ""])
    for issue in issues:
        if issue.code == "shortage":
            continue
        layer = by_id.get(issue.layer_id)
        review.append([
            issue.code, product(issue.product_id), warehouse(issue.wh_id), issue.month,
            issue.layer_id, layer.ref if layer else "",
            _number(layer.value) if layer else None, issue.detail])

    header = ["layer", "สินค้า", "คลัง", "เดือน", "เดิม", "ใหม่", "ส่วนต่าง"]
    for start in range(0, max(len(changes), 1), ROWS_PER_SHEET):
        number = start // ROWS_PER_SHEET + 1
        sheet = book.create_sheet(
            "รายการเปลี่ยน" if number == 1 else "รายการเปลี่ยน %s" % number)
        sheet.append(header)
        for row in changes[start:start + ROWS_PER_SHEET]:
            sheet.append(row)
    book.save(path)
