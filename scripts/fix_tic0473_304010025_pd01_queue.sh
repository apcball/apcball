#!/usr/bin/env bash
# TIC/2026/12/0473 step 3: 304010025 (product 9672) wh11 คลังผลิต FIFO queue.
# After the ADJ delete and quant 3 -> 0, the only open layer is 329397 (PD01/INT/261200077, +3 / 5,726.25,
# remaining 3 / 5,726.25) while ledger = quant = 0. User decision 2026-12-11: clear the queue.
#   stock_valuation_layer 329397 remaining_qty 3 -> 0, remaining_value 5,726.25 -> 0. quantity/value untouched.
# Modes: check (read-only) | dry (backup, apply, ROLLBACK) | apply (COMMIT).
# Undo: UPDATE stock_valuation_layer SET remaining_qty=3, remaining_value=5726.25 WHERE id=329397;
set -euo pipefail
MODE="${1:-check}"
case "$MODE" in check|dry|apply) ;; *) echo "usage: $0 check|dry|apply" >&2; exit 2;; esac
REMOTE_ENV='PW=$(grep -E "^db_password" /etc/instance1.conf); export PGPASSWORD="${PW#*= }"'

SHOW="SELECT 'layer_329397' t, remaining_qty::text a, remaining_value::text b FROM stock_valuation_layer WHERE id=329397
UNION ALL SELECT 'wh11_sum', sum(quantity)::text, sum(value)::text FROM stock_valuation_layer WHERE product_id=9672 AND warehouse_id=11
UNION ALL SELECT 'wh11_remaining', sum(remaining_qty)::text, sum(remaining_value)::text FROM stock_valuation_layer WHERE product_id=9672 AND warehouse_id=11
UNION ALL SELECT 'quant_pd01', sum(quantity)::text, sum(reserved_quantity)::text FROM stock_quant WHERE product_id=9672 AND location_id=92
ORDER BY 1;"

if [ "$MODE" = check ]; then
  echo "$SHOW" | ssh mog-prod "$REMOTE_ENV; PGOPTIONS='-c default_transaction_read_only=on' psql -h localhost -U odoo MOG_LIVE -q"
  exit 0
fi

END=$([ "$MODE" = apply ] && echo COMMIT || echo ROLLBACK)
STAMP=$(date +%Y%m%d_%H%M%S)
ssh mog-prod "$REMOTE_ENV; mkdir -p ~/db_backups && psql -h localhost -U odoo MOG_LIVE -At -c \"COPY (SELECT row_to_json(s)::text FROM stock_valuation_layer s WHERE id=329397) TO STDOUT\" > ~/db_backups/tic0473_queue_${STAMP}.json && wc -l ~/db_backups/tic0473_queue_${STAMP}.json"

ssh mog-prod "$REMOTE_ENV; psql -h localhost -U odoo MOG_LIVE -v ON_ERROR_STOP=1 -q" <<SQL
BEGIN;
SET LOCAL buz.valuation_lock_bypass = 'on';
DO \$\$ BEGIN
  IF (SELECT system_identifier FROM pg_control_system()) <> 7576184105925921775 THEN RAISE EXCEPTION 'not prod cluster'; END IF;
  IF NOT EXISTS (SELECT 1 FROM stock_valuation_layer WHERE id=329397 AND product_id=9672 AND warehouse_id=11 AND remaining_qty=3 AND remaining_value=5726.25)
  OR (SELECT count(*) FROM stock_valuation_layer WHERE product_id=9672 AND warehouse_id=11 AND (remaining_qty<>0 OR coalesce(remaining_value,0)<>0))<>1
  OR (SELECT coalesce(sum(quantity),0) FROM stock_quant WHERE product_id=9672 AND location_id=92)<>0
  THEN RAISE EXCEPTION 'precondition failed'; END IF;
END \$\$;
UPDATE stock_valuation_layer SET remaining_qty=0, remaining_value=0, write_date=now() AT TIME ZONE 'UTC' WHERE id=329397;
$SHOW
$END;
SQL
