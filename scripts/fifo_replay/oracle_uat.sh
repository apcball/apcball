#!/bin/bash
# Independent check of a dry run against the existing reports, on the UAT clone only.
# The odoo shell session is rolled back; nothing is kept.
#
# usage: oracle_uat.sh <dry run folder made with --target uat> [number of products]
#
# Prints, per product and warehouse (RM01, RM02, PD01, FG10) at 30/04/2026:
# the engine queue quantity against the po lot report ending lots, and writes the
# valuation report, Imex and stock card figures to <run>/baseline.tsv.
set -euo pipefail
RUN="$1"
COUNT="${2:-50}"
HERE="$(cd "$(dirname "$0")/.." && pwd)"

INPUT="$(cd "$HERE" && RUN="$RUN" COUNT="$COUNT" python3 - <<'PY'
import csv, io, json, os, random
from collections import defaultdict
from pathlib import Path
from fifo_replay import db, sql
from fifo_replay.load import load_layers
from fifo_replay.serialize import result_from_json
run = Path(os.environ["RUN"]).expanduser()
assert json.loads((run / "meta.json").read_text())["target"] == "uat", "needs a uat dry run"
layers = load_layers(run / "layers.csv")
result = result_from_json((run / "result.json").read_text())
codes = {int(r["id"]): r["code"] for r in csv.DictReader(
    io.StringIO(db.run_sql("uat", sql.extract_names()))) if r["kind"] == "warehouse"}
wanted = {w for w, c in codes.items() if c in ("RM01", "RM02", "PD01", "FG10")}
engine = defaultdict(float)
for lot in result.queue:
    engine[(lot.product_id, lot.wh_id)] += float(lot.qty)
active = sorted({l.product_id for l in layers
                 if l.wh_id in wanted and l.product_id not in result.blocked
                 and l.qty and l.acc.month == 4})
changed = sorted({l.product_id for l in layers if l.product_id in set(active)
                  and l.id in result.values and abs(result.values[l.id] - l.value) > 0.01})
rng = random.Random(7)
picked = set(rng.sample(changed, min(len(changed), int(os.environ["COUNT"]) // 2)))
rest = [p for p in active if p not in picked]
picked |= set(rng.sample(rest, min(len(rest), int(os.environ["COUNT"]) - len(picked))))
print(json.dumps({
    "warehouses": {w: codes[w] for w in wanted}, "products": sorted(picked),
    "engine": [[p, w, q] for (p, w), q in engine.items() if p in picked and w in wanted],
    "closing": [[p, w, float(q), float(v)] for (m, p, w), (q, v) in
                sorted(result.closing.items()) if p in picked and w in wanted]}))
PY
)"

OUTPUT="$(ssh mog-prod "docker exec -i -e ORACLE_INPUT='$INPUT' odoo odoo shell -c /etc/odoo/odoo.conf -d MOG_LIVE --no-http --log-level=error 2>/dev/null" <<'PYEOF'
import json, os
from collections import defaultdict
data = json.loads(os.environ["ORACLE_INPUT"])
env = env(user=2)
whs = {int(k): v for k, v in data["warehouses"].items()}
products = env["product.product"].browse(data["products"])
engine = {(p, w): q for p, w, q in data["engine"]}

# 1. po lot report: ending lots
wiz = env["buz.po.lot.wizard"].create({
    "date_from": "2026-04-01", "date_to": "2026-04-30",
    "product_ids": [(6, 0, products.ids)], "warehouse_ids": [(6, 0, list(whs))],
    "hide_zero": False, "show_lots_each_row": False})
lots = defaultdict(float)
unref = defaultdict(float)
for row in wiz._compute_rows():
    if row.get("line_type") != "lot":
        continue
    if row.get("warehouse_id"):
        lots[(row["product_id"], row["warehouse_id"])] += row.get("bal_qty") or 0.0
    else:
        unref[row["product_id"]] += row.get("bal_qty") or 0.0
pairs = sorted(set(lots) | set(engine))
differ = 0
for key in pairs:
    a, b = engine.get(key, 0.0), lots.get(key, 0.0)
    if abs(a - b) > 0.0001:
        differ += 1
        print("DIFF\t%s\t%s\t%s\tengine=%s\tpolot=%s\tunreferenced=%s" % (
            env["product.product"].browse(key[0]).default_code, whs[key[1]], key[0],
            round(a, 4), round(b, 4), round(unref.get(key[0], 0.0), 4)))
print("SUM\tproducts=%d\tpairs=%d\tdiffer=%d" % (len(products), len(pairs), differ))

# 2. baselines: valuation report, imex, stock card at 30/04
report = env["stock.fifo.valuation.report.wizard"].create({
    "date_from": "2026-04-01", "date_to": "2026-04-30",
    "product_ids": [(6, 0, products.ids)], "warehouse_ids": [(6, 0, list(whs))]})
env["stock.fifo.valuation.report"].init_results(report)
for r in env["stock.fifo.valuation.report"].search([("product_id", "in", products.ids)]):
    print("BASE\tvaluation\t%s\t%s\t%s\t%s" % (
        r.product_id.id, r.warehouse_id.id, r.ending_qty, r.ending_value))
imex = env["imex.inventory.report.wizard"].create({
    "date_from": "2026-04-01", "date_to": "2026-04-30",
    "product_ids": [(6, 0, products.ids)], "is_groupby_location": True})
env["imex.inventory.report"].init_results(imex)
card = env["buz.stock.card.report"]
for r in env["imex.inventory.report"].search([("product_id", "in", products.ids)]):
    location = r.location
    wh = location.warehouse_id.id
    if wh not in whs or location.usage != "internal":
        continue
    print("BASE\timex\t%s\t%s\t%s\t%s\t%s" % (
        r.product_id.id, wh, r.balance, getattr(r, "balance_amount", ""), location.id))
    d = card.get_stock_card_data(
        r.product_id.id, [location.id], "2026-04-01", "2026-04-30",
        page_size=1, page=0, company_ids=env.companies.ids)
    print("BASE\tstockcard\t%s\t%s\t%s\t\t%s" % (
        r.product_id.id, wh, d["closing_balance"], location.id))
for p, w, q, v in data["closing"]:
    print("BASE\tengine_closing\t%s\t%s\t%s\t%s" % (p, w, q, v))
env.cr.rollback()
PYEOF
)"

RUN_DIR="${RUN/#\~/$HOME}"
printf '%s\n' "$OUTPUT" | grep -E "^(DIFF|SUM)" || { echo "no result from odoo shell:"; printf '%s\n' "$OUTPUT" | tail -20; exit 1; }
printf '%s\n' "$OUTPUT" | grep -E "^BASE" > "$RUN_DIR/baseline.tsv"
echo "baseline rows: $(wc -l < "$RUN_DIR/baseline.tsv") -> $RUN_DIR/baseline.tsv"
