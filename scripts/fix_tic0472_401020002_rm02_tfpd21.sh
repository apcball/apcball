#!/usr/bin/env bash
# TIC/2026/12/0472 option B (user, 2026-12-11): fix the root cause at RM02 (warehouse 14) for 401020002.
#   1. SVL 275271 (RM02/TFPD21/26/09/00053 in-leg, PD01 -> RM02, 60 pcs, 23/09) value 1,927.23 -> 12,898.19,
#      unit_cost 214.9698 = the PD01 out-leg 275272 (-12,898.19).
#   2. Residue at qty 0 after that (expected +581.22) cleared by one qty-0 SVL, dated 1 s after out layer 320297
#      (2026-11-26 08:45:43 UTC), the point where RM02 returns to 0.
#   3. 320297 remaining_qty -0.5 -> 0 (quant/ledger are 0).
# No account.move. Modes: check | dry (backup, apply, ROLLBACK) | apply (COMMIT).
# Undo: UPDATE stock_valuation_layer SET value=1927.23, unit_cost=NULL WHERE id=275271;
#       DELETE the inserted 'TIC/2026/12/0472 B%' layer; UPDATE ... SET remaining_qty=-0.5 WHERE id=320297.
set -euo pipefail
MODE="${1:-check}"
case "$MODE" in check|dry|apply) ;; *) echo "usage: $0 check|dry|apply" >&2; exit 2;; esac
REMOTE_ENV='PW=$(grep -E "^db_password" /etc/instance1.conf); export PGPASSWORD="${PW#*= }"'
DESC='TIC/2026/12/0472 B ล้างส่วนต่างมูลค่า RM02 หลังแก้ขาเข้า RM02/TFPD21/26/09/00053'

SHOW="SELECT 'wh14' t, sum(quantity)::text q, sum(value)::text v, sum(remaining_qty)::text rq, sum(remaining_value)::text rv
  FROM stock_valuation_layer WHERE product_id=9933 AND warehouse_id=14
UNION ALL SELECT 'l'||id, quantity::text, value::text, remaining_qty::text, coalesce(unit_cost::text,'') || ' ' || coalesce(origin_remaining_value::text,'')
  FROM stock_valuation_layer WHERE id IN (275271,275272,320297)
UNION ALL SELECT 'new:'||id, quantity::text, value::text, remaining_qty::text, accounting_date::text FROM stock_valuation_layer
  WHERE product_id=9933 AND warehouse_id=14 AND description LIKE 'TIC/2026/12/0472%'
ORDER BY 1;"

if [ "$MODE" = check ]; then
  echo "$SHOW" | ssh mog-prod "$REMOTE_ENV; PGOPTIONS='-c default_transaction_read_only=on' psql -h localhost -U odoo MOG_LIVE -q"
  exit 0
fi

END=$([ "$MODE" = apply ] && echo COMMIT || echo ROLLBACK)
STAMP=$(date +%Y%m%d_%H%M%S)
ssh mog-prod "$REMOTE_ENV; mkdir -p ~/db_backups && pg_dump -h localhost -U odoo -Fc -t stock_valuation_layer MOG_LIVE -f ~/db_backups/tic0472_tfpd21_${STAMP}.dump && ls -l ~/db_backups/tic0472_tfpd21_${STAMP}.dump"

ssh mog-prod "$REMOTE_ENV; psql -h localhost -U odoo MOG_LIVE -v ON_ERROR_STOP=1 -q" <<SQL
BEGIN;
DO \$\$ BEGIN
  IF (SELECT system_identifier FROM pg_control_system()) <> 7576184105925921775 THEN RAISE EXCEPTION 'not prod cluster'; END IF;
  IF NOT EXISTS (SELECT 1 FROM stock_valuation_layer WHERE id=275271 AND product_id=9933 AND warehouse_id=14 AND quantity=60 AND value=1927.23 AND remaining_qty=0 AND stock_move_id=341988)
  OR NOT EXISTS (SELECT 1 FROM stock_valuation_layer WHERE id=275272 AND warehouse_id=11 AND value=-12898.19 AND stock_move_id=341988)
  OR NOT EXISTS (SELECT 1 FROM stock_valuation_layer WHERE id=320297 AND remaining_qty=-0.5)
  OR (SELECT sum(quantity) FROM stock_valuation_layer WHERE product_id=9933 AND warehouse_id=14)<>0
  OR (SELECT sum(value) FROM stock_valuation_layer WHERE product_id=9933 AND warehouse_id=14)<>-10389.74
  OR EXISTS (SELECT 1 FROM stock_valuation_layer WHERE product_id=9933 AND warehouse_id=14 AND description LIKE 'TIC/2026/12/0472%')
  THEN RAISE EXCEPTION 'precondition failed'; END IF;
END \$\$;
UPDATE stock_valuation_layer SET value=12898.19, unit_cost=214.9698, write_date=now() AT TIME ZONE 'UTC' WHERE id=275271;
INSERT INTO stock_valuation_layer (company_id, product_id, categ_id, warehouse_id, quantity, unit_cost, value,
    remaining_qty, remaining_value, description, accounting_date, create_date, write_date, create_uid, write_uid)
SELECT 1, 9933, t.categ_id, 14, 0, 0,
       -(SELECT sum(value) FROM stock_valuation_layer WHERE product_id=9933 AND warehouse_id=14), 0, 0, '$DESC',
       l.accounting_date + interval '1 second', l.create_date + interval '1 second', now() AT TIME ZONE 'UTC', 2, 2
  FROM product_product p JOIN product_template t ON t.id=p.product_tmpl_id, stock_valuation_layer l
 WHERE p.id=9933 AND l.id=320297;
UPDATE stock_valuation_layer SET remaining_qty=0, write_date=now() AT TIME ZONE 'UTC' WHERE id=320297;
$SHOW
$END;
SQL
