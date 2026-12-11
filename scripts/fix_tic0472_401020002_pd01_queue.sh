#!/usr/bin/env bash
# TIC/2026/12/0472 follow-up: 401020002, warehouse 11 (คลังผลิต). After removing the after-OB reset pair
# the book is 63 / 13,202.11 (sum quantity/value) but the FIFO queue holds 64 / 13,831.69.
# Bring the queue down to the book on the head layer (next to be consumed):
#   SVL 320296 remaining_qty 13.5 -> 12.5, remaining_value 2,824.58 -> 2,195.00 (-1 / -629.58).
# Only remaining_qty/remaining_value change; quantity/value/origin_* untouched.
# Modes: check (read-only) | dry (backup, apply, ROLLBACK) | apply (COMMIT).
# Undo: UPDATE stock_valuation_layer SET remaining_qty=13.5, remaining_value=2824.58 WHERE id=320296;
#   (only valid while 320296 has not been consumed further since the apply).
set -euo pipefail
MODE="${1:-check}"
case "$MODE" in check|dry|apply) ;; *) echo "usage: $0 check|dry|apply" >&2; exit 2;; esac
REMOTE_ENV='PW=$(grep -E "^db_password" /etc/instance1.conf); export PGPASSWORD="${PW#*= }"'

SHOW="SELECT 'head' t, remaining_qty::text rq, remaining_value::text rv, NULL::text q, NULL::text v FROM stock_valuation_layer WHERE id=320296
UNION ALL SELECT 'wh11', sum(remaining_qty)::text, sum(remaining_value)::text, sum(quantity)::text, sum(value)::text
  FROM stock_valuation_layer WHERE product_id=9933 AND warehouse_id=11
UNION ALL SELECT 'quant', NULL, NULL, quantity::text, NULL FROM stock_quant WHERE id=85818 ORDER BY 1;"

if [ "$MODE" = check ]; then
  echo "$SHOW" | ssh mog-prod "$REMOTE_ENV; PGOPTIONS='-c default_transaction_read_only=on' psql -h localhost -U odoo MOG_LIVE -q"
  exit 0
fi

END=$([ "$MODE" = apply ] && echo COMMIT || echo ROLLBACK)
STAMP=$(date +%Y%m%d_%H%M%S)
ssh mog-prod "$REMOTE_ENV; mkdir -p ~/db_backups && pg_dump -h localhost -U odoo -Fc -t stock_valuation_layer MOG_LIVE -f ~/db_backups/tic0472_queue_${STAMP}.dump && ls -l ~/db_backups/tic0472_queue_${STAMP}.dump"

ssh mog-prod "$REMOTE_ENV; psql -h localhost -U odoo MOG_LIVE -v ON_ERROR_STOP=1 -q" <<SQL
BEGIN;
SET LOCAL buz.valuation_lock_bypass = 'on';
DO \$\$ BEGIN
  IF (SELECT system_identifier FROM pg_control_system()) <> 7576184105925921775 THEN RAISE EXCEPTION 'not prod cluster'; END IF;
  IF NOT EXISTS (SELECT 1 FROM stock_valuation_layer WHERE id=320296 AND product_id=9933 AND warehouse_id=11 AND remaining_qty=13.5 AND remaining_value=2824.58)
  OR (SELECT sum(quantity) FROM stock_valuation_layer WHERE product_id=9933 AND warehouse_id=11)<>63
  OR (SELECT sum(value) FROM stock_valuation_layer WHERE product_id=9933 AND warehouse_id=11)<>13202.11
  OR (SELECT sum(remaining_qty) FROM stock_valuation_layer WHERE product_id=9933 AND warehouse_id=11)<>64
  OR (SELECT sum(remaining_value) FROM stock_valuation_layer WHERE product_id=9933 AND warehouse_id=11)<>13831.69
  THEN RAISE EXCEPTION 'precondition failed (queue moved since check)'; END IF;
END \$\$;
UPDATE stock_valuation_layer SET remaining_qty=12.5, remaining_value=2195.00, write_date=now() AT TIME ZONE 'UTC' WHERE id=320296;
$SHOW
$END;
SQL
