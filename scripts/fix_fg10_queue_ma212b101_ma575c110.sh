#!/usr/bin/env bash
# FG10 (warehouse 1) FIFO queue repair, 2026-12-11 (user request after TIC/2026/12/0473 follow-up).
# Ledger = quant = SVL qty for both products; only the queue (remaining_*) drifts.
#   MA212B101 (3972): FIFO replay from cut-off says head layer 280396 (FG10/2609148) holds 15, not 19
#     -> remaining_qty 19 -> 15. remaining_value is set so the warehouse queue value equals the SVL book value
#     (49,274.57): 10,735.00 -> 9,311.92 (= 15 x 565 + 836.92; the 836.92 is from 8 past outs booked at
#     non-FIFO cost, released on the next outs instead of rewriting booked COGS).
#   MA575C110 (4051): qty already right; head layer 318888 (FG10/2611100) remaining_value 4,250.00 -> 4,245.86
#     so queue value equals SVL value 46,745.86.
# Modes: check (read-only) | dry (backup, apply, ROLLBACK) | apply (COMMIT).
# Undo: UPDATE stock_valuation_layer SET remaining_qty=19, remaining_value=10735 WHERE id=280396;
#       UPDATE stock_valuation_layer SET remaining_value=4250 WHERE id=318888;
set -euo pipefail
MODE="${1:-check}"
case "$MODE" in check|dry|apply) ;; *) echo "usage: $0 check|dry|apply" >&2; exit 2;; esac
REMOTE_ENV='PW=$(grep -E "^db_password" /etc/instance1.conf); export PGPASSWORD="${PW#*= }"'

SHOW="SELECT pp.default_code code, sum(s.quantity) qty, round(sum(s.value),2) value, sum(s.remaining_qty) rq, round(sum(s.remaining_value),2) rv,
  (SELECT sum(quantity) FROM stock_quant q WHERE q.product_id=pp.id AND q.location_id=8) quant
FROM stock_valuation_layer s JOIN product_product pp ON pp.id=s.product_id
WHERE s.product_id IN (3972,4051) AND s.warehouse_id=1 GROUP BY pp.id, pp.default_code ORDER BY 1;"

if [ "$MODE" = check ]; then
  echo "$SHOW" | ssh mog-prod "$REMOTE_ENV; PGOPTIONS='-c default_transaction_read_only=on' psql -h localhost -U odoo MOG_LIVE -q"
  exit 0
fi

END=$([ "$MODE" = apply ] && echo COMMIT || echo ROLLBACK)
STAMP=$(date +%Y%m%d_%H%M%S)
ssh mog-prod "$REMOTE_ENV; mkdir -p ~/db_backups && psql -h localhost -U odoo MOG_LIVE -At -c \"COPY (SELECT row_to_json(s)::text FROM stock_valuation_layer s WHERE id IN (280396,318888)) TO STDOUT\" > ~/db_backups/fg10_queue_${STAMP}.json && wc -l ~/db_backups/fg10_queue_${STAMP}.json"

ssh mog-prod "$REMOTE_ENV; psql -h localhost -U odoo MOG_LIVE -v ON_ERROR_STOP=1 -q" <<SQL
BEGIN;
SET LOCAL buz.valuation_lock_bypass = 'on';
DO \$\$ BEGIN
  IF (SELECT system_identifier FROM pg_control_system()) <> 7576184105925921775 THEN RAISE EXCEPTION 'not prod cluster'; END IF;
  IF NOT EXISTS (SELECT 1 FROM stock_valuation_layer WHERE id=280396 AND product_id=3972 AND warehouse_id=1 AND remaining_qty=19 AND remaining_value=10735)
  OR NOT EXISTS (SELECT 1 FROM stock_valuation_layer WHERE id=318888 AND product_id=4051 AND warehouse_id=1 AND remaining_qty=5 AND remaining_value=4250)
  OR (SELECT round(sum(value),2) FROM stock_valuation_layer WHERE product_id=3972 AND warehouse_id=1)<>49274.57
  OR (SELECT round(sum(value),2) FROM stock_valuation_layer WHERE product_id=4051 AND warehouse_id=1)<>46745.86
  OR (SELECT sum(remaining_qty) FROM stock_valuation_layer WHERE product_id=3972 AND warehouse_id=1)<>88
  THEN RAISE EXCEPTION 'precondition failed'; END IF;
END \$\$;
UPDATE stock_valuation_layer SET remaining_qty=15, remaining_value=9311.92, write_date=now() AT TIME ZONE 'UTC' WHERE id=280396;
UPDATE stock_valuation_layer SET remaining_value=4245.86, write_date=now() AT TIME ZONE 'UTC' WHERE id=318888;
$SHOW
$END;
SQL
