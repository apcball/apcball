#!/usr/bin/env bash
# TIC/2026/12/0473: 304010025 (product 9672) at PD01/Stock (location 92, warehouse 11 คลังผลิต).
# Accounting OB 31/03 = 0, Odoo/Imex = 3. The 3 is the PRECUTOFF-ADJ-20260331 row created 2026-10-30
# (flush-offset fix). User decision 2026-12-11: delete it.
#   stock_valuation_layer 301215 (+3 / +4,908.73, remaining 0, no move link, no account move)
#   stock_move_line 338817 + stock_move 367036 (+3, Inventory adjustment -> PD01, 2026-03-31 08:01 UTC)
#   drop the three ids from precutoff_reset_after so run.sh rollback stays consistent.
# Quant 3 is NOT touched (user asked for the ADJ only). After: PD01 move ledger 0 vs quant 3.
# Nothing else references these rows (checked 2026-12-11).
# Uses the per-transaction bypass (SET LOCAL buz.valuation_lock_bypass='on'); lock date untouched.
# Modes: check (read-only) | dry (backup, apply, ROLLBACK) | apply (COMMIT).
# Undo: pg_restore the rows for the listed ids from the backup dump printed below.
set -euo pipefail
MODE="${1:-check}"
case "$MODE" in check|dry|apply) ;; *) echo "usage: $0 check|dry|apply" >&2; exit 2;; esac
REMOTE_ENV='PW=$(grep -E "^db_password" /etc/instance1.conf); export PGPASSWORD="${PW#*= }"'

SHOW="SELECT 'move' t, id, quantity::text q, NULL::text v FROM stock_move WHERE id=367036
UNION ALL SELECT 'line', id, quantity::text, NULL FROM stock_move_line WHERE id=338817
UNION ALL SELECT 'svl', id, quantity::text, value::text FROM stock_valuation_layer WHERE id=301215
UNION ALL SELECT 'quant_pd01', 9672, sum(quantity)::text, NULL FROM stock_quant WHERE product_id=9672 AND location_id=92
UNION ALL SELECT 'svl_wh11_sum', 9672, sum(quantity)::text, sum(value)::text FROM stock_valuation_layer WHERE product_id=9672 AND warehouse_id=11
UNION ALL SELECT 'svl_wh11_remaining', 9672, sum(remaining_qty)::text, sum(remaining_value)::text FROM stock_valuation_layer WHERE product_id=9672 AND warehouse_id=11
UNION ALL SELECT 'ledger_pd01', 9672, sum(CASE WHEN location_dest_id=92 THEN quantity ELSE -quantity END)::text, NULL
  FROM stock_move_line WHERE product_id=9672 AND state='done' AND (location_id=92 OR location_dest_id=92) AND location_id<>location_dest_id
UNION ALL SELECT 'pre_after', 0, count(*)::text, NULL FROM precutoff_reset_after
  WHERE (tbl='stock_move' AND id=367036) OR (tbl='stock_move_line' AND id=338817) OR (tbl='stock_valuation_layer' AND id=301215)
ORDER BY 1;"

if [ "$MODE" = check ]; then
  echo "$SHOW" | ssh mog-prod "$REMOTE_ENV; PGOPTIONS='-c default_transaction_read_only=on' psql -h localhost -U odoo MOG_LIVE -q"
  exit 0
fi

END=$([ "$MODE" = apply ] && echo COMMIT || echo ROLLBACK)
STAMP=$(date +%Y%m%d_%H%M%S)
ssh mog-prod "$REMOTE_ENV; mkdir -p ~/db_backups && pg_dump -h localhost -U odoo -Fc -t stock_move -t stock_move_line -t stock_valuation_layer -t precutoff_reset_after MOG_LIVE -f ~/db_backups/tic0473_${STAMP}.dump && ls -l ~/db_backups/tic0473_${STAMP}.dump"

ssh mog-prod "$REMOTE_ENV; psql -h localhost -U odoo MOG_LIVE -v ON_ERROR_STOP=1 -q" <<SQL
BEGIN;
SET LOCAL buz.valuation_lock_bypass = 'on';
DO \$\$ BEGIN
  IF (SELECT system_identifier FROM pg_control_system()) <> 7576184105925921775 THEN RAISE EXCEPTION 'not prod cluster'; END IF;
  IF NOT EXISTS (SELECT 1 FROM stock_valuation_layer WHERE id=301215 AND product_id=9672 AND warehouse_id=11 AND quantity=3 AND value=4908.73 AND remaining_qty=0 AND stock_move_id IS NULL AND account_move_id IS NULL)
  OR NOT EXISTS (SELECT 1 FROM stock_move WHERE id=367036 AND product_id=9672 AND reference='PRECUTOFF-ADJ-20260331' AND location_dest_id=92 AND quantity=3)
  OR NOT EXISTS (SELECT 1 FROM stock_move_line WHERE id=338817 AND move_id=367036 AND location_dest_id=92 AND quantity=3)
  OR (SELECT count(*) FROM stock_move_line WHERE move_id=367036)<>1
  THEN RAISE EXCEPTION 'precondition failed'; END IF;
END \$\$;
DELETE FROM stock_valuation_layer WHERE id=301215;
DELETE FROM stock_move_line WHERE id=338817;
DELETE FROM stock_move WHERE id=367036;
DELETE FROM precutoff_reset_after WHERE (tbl,id) IN (('stock_move',367036),('stock_move_line',338817),('stock_valuation_layer',301215));
$SHOW
$END;
SQL
