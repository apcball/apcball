#!/usr/bin/env bash
# TIC/2026/12/0473 step 5: 304010025 (product 9672) RM02 (warehouse 14) FIFO queue drift 3.
# Cause: 2026-10-30 09:36 the RM02 receipt layer 301394 (MOW261000125, +5 @1,756) was consumed 3 / 5,268 by the
# cross-warehouse vacuum of PD01 out-leg 301176 (RM02/TFPD21/26/10/00071), usage 165802 (bug fixed in code 11-09).
# FIFO replay of RM02 from cut-off says 301394 must hold 5 / 8,780. User decision 2026-12-11: fix it.
#   stock_valuation_layer 301394 remaining_qty 2 -> 5, remaining_value 3,512 -> 8,780. Usage 165802 kept as history.
# Modes: check (read-only) | dry (backup, apply, ROLLBACK) | apply (COMMIT).
# Undo: UPDATE stock_valuation_layer SET remaining_qty=2, remaining_value=3512 WHERE id=301394;
set -euo pipefail
MODE="${1:-check}"
case "$MODE" in check|dry|apply) ;; *) echo "usage: $0 check|dry|apply" >&2; exit 2;; esac
REMOTE_ENV='PW=$(grep -E "^db_password" /etc/instance1.conf); export PGPASSWORD="${PW#*= }"'

SHOW="SELECT 'layer_301394' t, remaining_qty::text a, remaining_value::text b FROM stock_valuation_layer WHERE id=301394
UNION ALL SELECT 'wh14_sum', sum(quantity)::text, sum(value)::text FROM stock_valuation_layer WHERE product_id=9672 AND warehouse_id=14
UNION ALL SELECT 'wh14_remaining', sum(remaining_qty)::text, sum(remaining_value)::text FROM stock_valuation_layer WHERE product_id=9672 AND warehouse_id=14
UNION ALL SELECT 'quant_rm02', sum(quantity)::text, sum(reserved_quantity)::text FROM stock_quant WHERE product_id=9672 AND location_id=116
ORDER BY 1;"

if [ "$MODE" = check ]; then
  echo "$SHOW" | ssh mog-prod "$REMOTE_ENV; PGOPTIONS='-c default_transaction_read_only=on' psql -h localhost -U odoo MOG_LIVE -q"
  exit 0
fi

END=$([ "$MODE" = apply ] && echo COMMIT || echo ROLLBACK)
STAMP=$(date +%Y%m%d_%H%M%S)
ssh mog-prod "$REMOTE_ENV; mkdir -p ~/db_backups && psql -h localhost -U odoo MOG_LIVE -At -c \"COPY (SELECT row_to_json(s)::text FROM stock_valuation_layer s WHERE id=301394) TO STDOUT\" > ~/db_backups/tic0473_rm02_${STAMP}.json && wc -l ~/db_backups/tic0473_rm02_${STAMP}.json"

ssh mog-prod "$REMOTE_ENV; psql -h localhost -U odoo MOG_LIVE -v ON_ERROR_STOP=1 -q" <<SQL
BEGIN;
SET LOCAL buz.valuation_lock_bypass = 'on';
DO \$\$ BEGIN
  IF (SELECT system_identifier FROM pg_control_system()) <> 7576184105925921775 THEN RAISE EXCEPTION 'not prod cluster'; END IF;
  IF NOT EXISTS (SELECT 1 FROM stock_valuation_layer WHERE id=301394 AND product_id=9672 AND warehouse_id=14 AND quantity=5 AND value=8780 AND remaining_qty=2 AND remaining_value=3512)
  OR (SELECT sum(remaining_qty) FROM stock_valuation_layer WHERE product_id=9672 AND warehouse_id=14)<>23
  OR (SELECT sum(quantity) FROM stock_quant WHERE product_id=9672 AND location_id=116)<>26
  THEN RAISE EXCEPTION 'precondition failed'; END IF;
END \$\$;
UPDATE stock_valuation_layer SET remaining_qty=5, remaining_value=8780, write_date=now() AT TIME ZONE 'UTC' WHERE id=301394;
$SHOW
$END;
SQL
