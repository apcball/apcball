#!/usr/bin/env bash
# TIC/2026/12/0471: re-date model-change adjustments ADJ-260401 / ADJ-260402 from 2026-03-31 17:00:00 UTC
# (= 1 Apr 00:00 Thai) to 2026-03-31 16:59:59.999999 UTC (= 31 Mar 23:59:59 Thai), so they fall in March,
# after receipt FG50/FG50-RE/00021 (2026-03-31 00:55 UTC) that brought the goods in.
# Round 1 (2026-12-11 13:55) wrongly used 2026-03-30 16:59:59.999999 UTC (= 30 Mar 23:59:59 Thai), which put
# the ADJ into the opening balance before the receipt (FG50 OB -6/-2 on the old codes). Round 2 moves it
# from that value to the correct one: OLD defaults to the round-1 value; OLD="2026-03-31 17:00:00" for a fresh DB.
# Touches: stock_move.date (4), stock_move_line.date (4), stock_valuation_layer create_date+accounting_date (4).
# qty/value/warehouse untouched. No account.move exists for these layers.
#
# Uses the sanctioned per-transaction bypass (SET LOCAL buz.valuation_lock_bypass='on'); lock_date/triggers untouched.
# Modes (first arg): check (read-only) | dry (backup, UPDATE, ROLLBACK) | apply (COMMIT).
# Rollback after apply: set the same columns back to $OLD for
#   stock_move 361826,361827,361840,361841 / stock_move_line 332571,332572,332608,332609 /
#   stock_valuation_layer 294491,294492,294530,294531.
set -euo pipefail
MODE="${1:-check}"
case "$MODE" in check|dry|apply) ;; *) echo "usage: $0 check|dry|apply" >&2; exit 2;; esac
MV="361826,361827,361840,361841"; ML="332571,332572,332608,332609"; SVL="294491,294492,294530,294531"
OLD="${OLD:-2026-03-30 16:59:59.999999}"; NEW="2026-03-31 16:59:59.999999"
REMOTE_ENV='PW=$(grep -E "^db_password" /etc/instance1.conf); export PGPASSWORD="${PW#*= }"'

SHOW="SELECT 'move' t,id,date::text d,NULL::text a FROM stock_move WHERE id IN ($MV)
UNION ALL SELECT 'line',id,date::text,NULL FROM stock_move_line WHERE id IN ($ML)
UNION ALL SELECT 'svl',id,create_date::text,accounting_date::text FROM stock_valuation_layer WHERE id IN ($SVL) ORDER BY 1,2;"

if [ "$MODE" = check ]; then
  echo "$SHOW" | ssh mog-prod "$REMOTE_ENV; PGOPTIONS='-c default_transaction_read_only=on' psql -h localhost -U odoo MOG_LIVE -q"
  exit 0
fi

END=$([ "$MODE" = apply ] && echo COMMIT || echo ROLLBACK)
STAMP=$(date +%Y%m%d_%H%M%S)
ssh mog-prod "$REMOTE_ENV; mkdir -p ~/db_backups && pg_dump -h localhost -U odoo -Fc -t stock_move -t stock_move_line -t stock_valuation_layer MOG_LIVE -f ~/db_backups/adj_redate_${STAMP}.dump && ls -l ~/db_backups/adj_redate_${STAMP}.dump"

ssh mog-prod "$REMOTE_ENV; psql -h localhost -U odoo MOG_LIVE -v ON_ERROR_STOP=1 -q" <<SQL
BEGIN;
SET LOCAL buz.valuation_lock_bypass = 'on';
DO \$\$ BEGIN
  IF (SELECT count(*) FROM stock_move WHERE id IN ($MV) AND date='$OLD')<>4
  OR (SELECT count(*) FROM stock_move_line WHERE id IN ($ML) AND date='$OLD')<>4
  OR (SELECT count(*) FROM stock_valuation_layer WHERE id IN ($SVL) AND stock_move_id IN ($MV) AND accounting_date='$OLD')<>4
  THEN RAISE EXCEPTION 'precondition failed'; END IF;
END \$\$;
UPDATE stock_move SET date='$NEW', write_date=now() AT TIME ZONE 'UTC' WHERE id IN ($MV);
UPDATE stock_move_line SET date='$NEW', write_date=now() AT TIME ZONE 'UTC' WHERE id IN ($ML);
UPDATE stock_valuation_layer SET create_date='$NEW', accounting_date='$NEW', write_date=now() AT TIME ZONE 'UTC' WHERE id IN ($SVL);
$SHOW
$END;
SQL
