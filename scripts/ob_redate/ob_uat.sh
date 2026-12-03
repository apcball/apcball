#!/usr/bin/env bash
# Redate late MOGEN_OB receipts on UAT (docker stack on mog-prod, DB MOG_LIVE copy).
#   ob_uat.sh <ids> "<new date UTC>"          dry run, rolled back
#   ob_uat.sh <ids> "<new date UTC>" apply    backup, rehearse, commit
set -euo pipefail
HERE="$(cd "$(dirname "$0")" && pwd)"
OUT="$HOME/Desktop/ob_redate"; mkdir -p "$OUT"
STAMP="$(date +%Y%m%d_%H%M%S)"
ids="${1:?ids, e.g. 15069,15070}"; new="${2:?new date in UTC, e.g. 2026-03-31 00:55:00}"
[[ "$ids" =~ ^[0-9]+(,[0-9]+)*$ ]] || { echo "bad ids"; exit 1; }
[[ "$new" =~ ^[0-9]{4}-[0-9]{2}-[0-9]{2}\ [0-9]{2}:[0-9]{2}:[0-9]{2}$ ]] || { echo "bad date"; exit 1; }

run() {  # $1 = APPLY value, $2 = log file
    ssh mog-prod "docker exec -i -e APPLY=$1 -e ONLY=$ids -e NEW_DATE='$new' odoo odoo shell -c /etc/odoo/odoo.conf -d MOG_LIVE --no-http" \
        < "$HERE/ob_redate.py" > "$2" 2> "$2.err"
}

run 0 "$OUT/uat_pre_$STAMP.log"
grep -v '^REVERT>' "$OUT/uat_pre_$STAMP.log" | grep -v -E '^[0-9]{4}-[0-9]{2}-[0-9]{2} [0-9:,]+ [0-9]+ '
grep -q 'all checks passed' "$OUT/uat_pre_$STAMP.log" || { echo "rehearsal failed, nothing applied"; exit 1; }
[[ "${3:-}" == apply ]] || exit 0

ssh mog-prod "set -e; mkdir -p ~/db_backups; f=~/db_backups/uat_ob_redate_$STAMP.dump;
    docker exec postgres sh -c 'pg_dump -U \"\$POSTGRES_USER\" -Fc -t stock_picking -t stock_move -t stock_move_line -t stock_valuation_layer MOG_LIVE' > \$f;
    test \$(docker exec -i postgres pg_restore -l < \$f | grep -c 'TABLE DATA') -eq 4; ls -lh \$f"
{ echo 'BEGIN;'; sed -n 's/^REVERT> //p' "$OUT/uat_pre_$STAMP.log"; echo 'COMMIT;'; } > "$OUT/uat_revert_$STAMP.sql"
test "$(grep -c '^UPDATE' "$OUT/uat_revert_$STAMP.sql")" -gt 0
echo "revert file: $OUT/uat_revert_$STAMP.sql"

run 1 "$OUT/uat_apply_$STAMP.log"
grep -E '^(DB |=== |  must-not|COMMITTED|ROLLED)|SKIPPED' "$OUT/uat_apply_$STAMP.log"
grep -q '^COMMITTED' "$OUT/uat_apply_$STAMP.log"
