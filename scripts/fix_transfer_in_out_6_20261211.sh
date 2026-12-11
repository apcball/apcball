#!/usr/bin/env bash
# Repair the 6 inter-warehouse transfers created on MOG_LIVE after 2026-11-26 whose in leg != out leg
# (bugs A/B fixed in stock_fifo_by_location 17.0.2.6.4, commit 3f3de1d8). In leg := out leg, and every layer
# that already consumed a wrong in leg is corrected the same way, so no qty-0 residue layer is needed.
#
#  A (source short, in leg = abs(negative location history)):
#   1. EMTN26110224 UF0004100  in 324455 (RM11)  14.41 -> 337.20  (unconsumed)
#   2. EMTN26120009 UF0004100  in 323537 (RM11)  28.82 -> 674.40  (unconsumed)
#   3. BG-PJ261200007 SWH006100 in 324705 (ST03) 12.15 -> 449.31  (unconsumed)
#   4. EMTN26120009 WD0001A100 in 323541 (RM11)   0.35 -> 232.11; it settled the pending out 298309
#      (RM11/IMTN/00740, -237.15) through negative-inventory revaluation 325695 236.80 -> 5.04 (= 237.15-232.11)
#  B (zero-cost origin, out leg 0, in leg kept stock_by_locations value):
#   5. FG10/INT/26/12/00034 SPV0046I0010000 in 325896 (FG10) 18.59 -> 0; consumed by POS out 328034 -18.59 -> 0
#   6. FG10/INT/26/12/00063 MO050C100 in 328256 (FG10) 75.99 -> 0; consumed by transfer EMTN26120064
#      out 328499 -75.99 -> 0 (consumed_origin_splits value -> 0) and its in leg 328498 (RM11) 75.99 -> 0
#  stock_valuation_layer_usage rows 183610/185670/186009 follow the new values.
# No account.move on any of these layers. December is not locked.
# Modes: check (read-only) | dry (backup, apply, ROLLBACK) | apply (COMMIT). Undo: restore the rows from the backup dump.
set -euo pipefail
MODE="${1:-check}"
case "$MODE" in check|dry|apply) ;; *) echo "usage: $0 check|dry|apply" >&2; exit 2;; esac
REMOTE_ENV='PW=$(grep -E "^db_password" /etc/instance1.conf); export PGPASSWORD="${PW#*= }"'
IDS="324455,324456,323537,323538,324705,324706,323541,323542,325695,325896,325897,328034,328256,328257,328498,328499"
MOVES="389148,389769,389771,390752,392196,395189,395871"

SHOW="SELECT l.id, m.reference, l.warehouse_id wh, l.quantity q, l.value v, round(l.unit_cost::numeric,4) uc,
  l.remaining_qty rq, l.remaining_value rv, round(l.origin_remaining_value::numeric,4) orv, l.consumed_origin_splits cos
  FROM stock_valuation_layer l LEFT JOIN stock_move m ON m.id=l.stock_move_id WHERE l.id IN ($IDS) ORDER BY l.stock_move_id, l.id;
SELECT m.reference, p.default_code, round(sum(l.value)::numeric,2) net_in_plus_out
  FROM stock_valuation_layer l JOIN stock_move m ON m.id=l.stock_move_id JOIN product_product p ON p.id=l.product_id
 WHERE l.stock_move_id IN ($MOVES) GROUP BY 1,2 ORDER BY 1,2;
SELECT id, stock_valuation_layer_id, dest_stock_valuation_layer_id, value FROM stock_valuation_layer_usage WHERE id IN (183610,185670,186009) ORDER BY id;"

if [ "$MODE" = check ]; then
  echo "$SHOW" | ssh mog-prod "$REMOTE_ENV; PGOPTIONS='-c default_transaction_read_only=on' psql -h localhost -U odoo MOG_LIVE -q -P pager=off"
  exit 0
fi

END=$([ "$MODE" = apply ] && echo COMMIT || echo ROLLBACK)
STAMP=$(date +%Y%m%d_%H%M%S)
ssh mog-prod "$REMOTE_ENV; mkdir -p ~/db_backups && pg_dump -h localhost -U odoo -Fc -t stock_valuation_layer -t stock_valuation_layer_usage MOG_LIVE -f ~/db_backups/transfer6_${STAMP}.dump && ls -l ~/db_backups/transfer6_${STAMP}.dump"

ssh mog-prod "$REMOTE_ENV; psql -h localhost -U odoo MOG_LIVE -v ON_ERROR_STOP=1 -q -P pager=off" <<SQL
BEGIN;
DO \$\$
DECLARE r record;
BEGIN
  IF (SELECT system_identifier FROM pg_control_system()) <> 7576184105925921775 THEN RAISE EXCEPTION 'not prod cluster'; END IF;
  FOR r IN SELECT * FROM (VALUES
      (324455, 14.41, 1.0), (323537, 28.82, 2.0), (324705, 12.15, 3.0), (323541, 0.35, 0.0),
      (325695, 236.80, NULL), (325896, 18.59, 0.0), (328034, -18.59, 0.0), (328256, 75.99, 0.0),
      (328499, -75.99, 0.0), (328498, 75.99, 1.0)) AS t(id, v, rq)
  LOOP
    IF NOT EXISTS (SELECT 1 FROM stock_valuation_layer WHERE id=r.id AND value=r.v AND account_move_id IS NULL
                   AND (r.rq IS NULL OR remaining_qty=r.rq)) THEN
      RAISE EXCEPTION 'precondition failed on layer %', r.id;
    END IF;
  END LOOP;
  IF (SELECT value FROM stock_valuation_layer WHERE id=324456)<>-337.20 OR (SELECT value FROM stock_valuation_layer WHERE id=323538)<>-674.40
  OR (SELECT value FROM stock_valuation_layer WHERE id=324706)<>-449.31 OR (SELECT value FROM stock_valuation_layer WHERE id=323542)<>-232.11
  OR (SELECT value FROM stock_valuation_layer WHERE id=325897)<>0 OR (SELECT value FROM stock_valuation_layer WHERE id=328257)<>0
  OR (SELECT count(*) FROM stock_valuation_layer_usage WHERE id IN (183610,185670,186009))<>3
  OR EXISTS (SELECT 1 FROM stock_valuation_layer_usage WHERE stock_valuation_layer_id IN (324455,323537,324705,328498))
  THEN RAISE EXCEPTION 'precondition failed (out legs / usage)'; END IF;
END \$\$;
-- A: unconsumed in legs := out leg (value, unit_cost, remaining_value, origin_remaining_value)
UPDATE stock_valuation_layer SET value=t.v, unit_cost=t.v/quantity, remaining_value=t.v, origin_remaining_value=t.v,
       write_date=now() AT TIME ZONE 'UTC'
  FROM (VALUES (324455, 337.20), (323537, 674.40), (324705, 449.31)) t(id, v) WHERE stock_valuation_layer.id=t.id;
-- A4: consumed in leg + the revaluation that settled the pending out
UPDATE stock_valuation_layer SET value=232.11, unit_cost=232.11, origin_remaining_value=232.11, write_date=now() AT TIME ZONE 'UTC' WHERE id=323541;
UPDATE stock_valuation_layer SET value=5.04, write_date=now() AT TIME ZONE 'UTC' WHERE id=325695;
UPDATE stock_valuation_layer_usage SET value=232.11, write_date=now() AT TIME ZONE 'UTC' WHERE id=183610;
-- B: zero-cost chains
UPDATE stock_valuation_layer SET value=0, unit_cost=0, write_date=now() AT TIME ZONE 'UTC' WHERE id IN (325896, 328034, 328256);
UPDATE stock_valuation_layer SET value=0, unit_cost=0, consumed_origin_splits='[[294437, 1.0, 0.0]]', write_date=now() AT TIME ZONE 'UTC' WHERE id=328499;
UPDATE stock_valuation_layer SET value=0, unit_cost=0, remaining_value=0, write_date=now() AT TIME ZONE 'UTC' WHERE id=328498;
UPDATE stock_valuation_layer_usage SET value=0, write_date=now() AT TIME ZONE 'UTC' WHERE id IN (185670, 186009);
$SHOW
$END;
SQL
