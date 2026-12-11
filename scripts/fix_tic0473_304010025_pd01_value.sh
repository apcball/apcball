#!/usr/bin/env bash
# TIC/2026/12/0473 step 4: 304010025 (product 9672) wh11 คลังผลิต value residue.
# After ADJ delete, quant 0 and queue clear: wh11 SVL qty 0 / value 817.52. User decision 2026-12-11: zero it.
# Same pattern as SVL 327949 (2026-12-09): one qty-0 layer, value -817.52, no move, no account move, dated now.
# Modes: check (read-only) | dry (insert, ROLLBACK) | apply (COMMIT).
# Undo: DELETE FROM stock_valuation_layer WHERE description LIKE 'ZERO-PD01-304010025-20261211%';
set -euo pipefail
MODE="${1:-check}"
case "$MODE" in check|dry|apply) ;; *) echo "usage: $0 check|dry|apply" >&2; exit 2;; esac
REMOTE_ENV='PW=$(grep -E "^db_password" /etc/instance1.conf); export PGPASSWORD="${PW#*= }"'

SHOW="SELECT 'wh11_sum' t, sum(quantity)::text a, sum(value)::text b FROM stock_valuation_layer WHERE product_id=9672 AND warehouse_id=11
UNION ALL SELECT 'wh11_remaining', sum(remaining_qty)::text, sum(remaining_value)::text FROM stock_valuation_layer WHERE product_id=9672 AND warehouse_id=11
UNION ALL SELECT 'new_layer', max(id)::text, max(value)::text FROM stock_valuation_layer WHERE description LIKE 'ZERO-PD01-304010025-20261211%'
ORDER BY 1;"

if [ "$MODE" = check ]; then
  echo "$SHOW" | ssh mog-prod "$REMOTE_ENV; PGOPTIONS='-c default_transaction_read_only=on' psql -h localhost -U odoo MOG_LIVE -q"
  exit 0
fi

END=$([ "$MODE" = apply ] && echo COMMIT || echo ROLLBACK)
ssh mog-prod "$REMOTE_ENV; psql -h localhost -U odoo MOG_LIVE -v ON_ERROR_STOP=1 -q" <<SQL
BEGIN;
DO \$\$ BEGIN
  IF (SELECT system_identifier FROM pg_control_system()) <> 7576184105925921775 THEN RAISE EXCEPTION 'not prod cluster'; END IF;
  IF (SELECT sum(quantity) FROM stock_valuation_layer WHERE product_id=9672 AND warehouse_id=11)<>0
  OR (SELECT sum(value) FROM stock_valuation_layer WHERE product_id=9672 AND warehouse_id=11)<>817.52
  OR (SELECT sum(remaining_qty) FROM stock_valuation_layer WHERE product_id=9672 AND warehouse_id=11)<>0
  OR EXISTS (SELECT 1 FROM stock_valuation_layer WHERE description LIKE 'ZERO-PD01-304010025-20261211%')
  THEN RAISE EXCEPTION 'precondition failed'; END IF;
END \$\$;
INSERT INTO stock_valuation_layer (company_id, product_id, categ_id, create_uid, write_uid, description,
  quantity, unit_cost, value, remaining_qty, remaining_value, create_date, write_date, warehouse_id, accounting_date)
VALUES (1, 9672, 3399, 2, 2, 'ZERO-PD01-304010025-20261211 ล้างมูลค่าค้าง (qty 0) คลังผลิต TIC/2026/12/0473',
  0, 0, -817.52, 0, 0, now() AT TIME ZONE 'UTC', now() AT TIME ZONE 'UTC', 11, now() AT TIME ZONE 'UTC');
$SHOW
$END;
SQL
