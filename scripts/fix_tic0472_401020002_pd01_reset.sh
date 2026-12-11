#!/usr/bin/env bash
# TIC/2026/12/0472: 401020002 at PD01/Stock (location 92, warehouse 11 คลังผลิต).
# Remove the after-OB PRECUTOFF-RESET-20261201 pair (user decision 2026-12-11) and bring the quant in line:
#   stock_valuation_layer 323840 (+0.5 / +111, remaining 0)
#   stock_move_line 360162 + stock_move 390040 (+1, Inventory adjustment -> PD01, 2026-03-31 09:00 UTC)
#   stock_quant 85818 quantity 64 -> 63
#   drop the three ids from precutoff_reset_insert / precutoff_reset_after so run.sh rollback stays consistent.
# The pre-OB pair (move 390024 / SVL 323839) is kept. Nothing else references these rows (checked 2026-12-11).
# Uses the per-transaction bypass (SET LOCAL buz.valuation_lock_bypass='on'); lock date untouched.
# Modes: check (read-only) | dry (backup, apply, ROLLBACK) | apply (COMMIT).
# Undo: pg_restore the rows from the backup dump printed below (data-only for the listed ids) and set quant 85818 back to 64.
set -euo pipefail
MODE="${1:-check}"
case "$MODE" in check|dry|apply) ;; *) echo "usage: $0 check|dry|apply" >&2; exit 2;; esac
REMOTE_ENV='PW=$(grep -E "^db_password" /etc/instance1.conf); export PGPASSWORD="${PW#*= }"'

SHOW="SELECT 'move' t, id, quantity::text q, NULL::text v FROM stock_move WHERE id=390040
UNION ALL SELECT 'line', id, quantity::text, NULL FROM stock_move_line WHERE id=360162
UNION ALL SELECT 'svl', id, quantity::text, value::text FROM stock_valuation_layer WHERE id=323840
UNION ALL SELECT 'quant', id, quantity::text, NULL FROM stock_quant WHERE id=85818
UNION ALL SELECT 'svl_wh11_sum', 9933, sum(quantity)::text, sum(value)::text FROM stock_valuation_layer WHERE product_id=9933 AND warehouse_id=11
UNION ALL SELECT 'ledger_pd01', 9933, sum(CASE WHEN location_dest_id=92 THEN quantity ELSE -quantity END)::text, NULL
  FROM stock_move_line WHERE product_id=9933 AND state='done' AND (location_id=92 OR location_dest_id=92) AND location_id<>location_dest_id
ORDER BY 1;"

if [ "$MODE" = check ]; then
  echo "$SHOW" | ssh mog-prod "$REMOTE_ENV; PGOPTIONS='-c default_transaction_read_only=on' psql -h localhost -U odoo MOG_LIVE -q"
  exit 0
fi

END=$([ "$MODE" = apply ] && echo COMMIT || echo ROLLBACK)
STAMP=$(date +%Y%m%d_%H%M%S)
ssh mog-prod "$REMOTE_ENV; mkdir -p ~/db_backups && pg_dump -h localhost -U odoo -Fc -t stock_move -t stock_move_line -t stock_valuation_layer -t stock_quant -t precutoff_reset_insert -t precutoff_reset_after MOG_LIVE -f ~/db_backups/tic0472_${STAMP}.dump && ls -l ~/db_backups/tic0472_${STAMP}.dump"

ssh mog-prod "$REMOTE_ENV; psql -h localhost -U odoo MOG_LIVE -v ON_ERROR_STOP=1 -q" <<SQL
BEGIN;
SET LOCAL buz.valuation_lock_bypass = 'on';
DO \$\$ BEGIN
  IF (SELECT system_identifier FROM pg_control_system()) <> 7576184105925921775 THEN RAISE EXCEPTION 'not prod cluster'; END IF;
  IF NOT EXISTS (SELECT 1 FROM stock_valuation_layer WHERE id=323840 AND product_id=9933 AND warehouse_id=11 AND quantity=0.5 AND value=111 AND remaining_qty=0 AND stock_move_id IS NULL)
  OR NOT EXISTS (SELECT 1 FROM stock_move WHERE id=390040 AND product_id=9933 AND reference='PRECUTOFF-RESET-20261201' AND location_dest_id=92 AND quantity=1)
  OR NOT EXISTS (SELECT 1 FROM stock_move_line WHERE id=360162 AND move_id=390040 AND location_dest_id=92 AND quantity=1)
  OR (SELECT count(*) FROM stock_move_line WHERE move_id=390040)<>1
  OR NOT EXISTS (SELECT 1 FROM stock_quant WHERE id=85818 AND product_id=9933 AND location_id=92 AND quantity=64 AND reserved_quantity=0)
  THEN RAISE EXCEPTION 'precondition failed'; END IF;
END \$\$;
DELETE FROM stock_valuation_layer WHERE id=323840;
DELETE FROM stock_move_line WHERE id=360162;
DELETE FROM stock_move WHERE id=390040;
UPDATE stock_quant SET quantity=63, write_date=now() AT TIME ZONE 'UTC' WHERE id=85818;
DELETE FROM precutoff_reset_insert WHERE (tbl,id) IN (('stock_move',390040),('stock_move_line',360162),('stock_valuation_layer',323840));
DELETE FROM precutoff_reset_after WHERE (tbl,id) IN (('stock_move',390040),('stock_move_line',360162),('stock_valuation_layer',323840));
$SHOW
$END;
SQL
