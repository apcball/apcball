#!/usr/bin/env bash
# Redate late MOGEN_OB receipts on PRODUCTION (MOG_LIVE). Run by a person, one step at a time.
#   ob_prod.sh list                    read-only list
#   ob_prod.sh dry [ids]               run the wizard and roll back
#   ob_prod.sh backup                  dump the four affected tables
#   ob_prod.sh apply <ids>             backup, then run the wizard and commit
#   ob_prod.sh revert <revert.sql>     restore the original dates
set -euo pipefail
HERE="$(cd "$(dirname "$0")" && pwd)"
OUT="$HOME/Desktop/ob_redate"; mkdir -p "$OUT"
STAMP="$(date +%Y%m%d_%H%M%S)"
SHELL_CMD='python3 odoo-bin shell -c /etc/instance1.conf -d MOG_LIVE --no-http --logfile=/dev/stderr'
ENTER='cd /opt/instance1/odoo17 && source /opt/instance1/odoo17-venv/bin/activate'
PGENV='export PGPASSWORD="$(sed -n "s/^db_password *= *//p" /etc/instance1.conf)"'

check_ids() { [[ "$1" =~ ^[0-9]+(,[0-9]+)*$ ]] || { echo "ids must look like 15069,15070"; exit 1; }; }

backup() {
    ssh mog-prod "set -e; $PGENV; mkdir -p ~/db_backups; f=~/db_backups/ob_redate_$STAMP.dump;
        pg_dump -h localhost -U odoo -Fc -t stock_picking -t stock_move -t stock_move_line -t stock_valuation_layer -f \$f MOG_LIVE;
        test \$(pg_restore -l \$f | grep -c 'TABLE DATA') -eq 4; ls -lh \$f"
}

case "${1:-}" in
    list)
        ssh mog-prod "$ENTER && $SHELL_CMD" < "$HERE/ob_list_shell.py" 2>"$OUT/list_$STAMP.err" | tee "$OUT/list_$STAMP.txt"
        ;;
    dry)
        ids="${2:-15069,15070,15065}"; check_ids "$ids"
        ssh mog-prod "$ENTER && ONLY=$ids $SHELL_CMD" < "$HERE/ob_redate.py" >"$OUT/dry_$STAMP.log" 2>"$OUT/dry_$STAMP.err"
        grep -v '^REVERT>' "$OUT/dry_$STAMP.log"
        grep -q 'all checks passed' "$OUT/dry_$STAMP.log"
        ;;
    backup)
        backup
        ;;
    apply)
        ids="${2:?apply needs ids, e.g. 15069,15070}"; check_ids "$ids"
        backup
        # Save the revert file from a rolled-back rehearsal before anything is committed.
        ssh mog-prod "$ENTER && ONLY=$ids $SHELL_CMD" < "$HERE/ob_redate.py" >"$OUT/pre_$STAMP.log" 2>"$OUT/pre_$STAMP.err"
        grep -q 'all checks passed' "$OUT/pre_$STAMP.log" || { echo "rehearsal failed, nothing applied"; cat "$OUT/pre_$STAMP.log"; exit 1; }
        { echo 'BEGIN;'; sed -n 's/^REVERT> //p' "$OUT/pre_$STAMP.log"; echo 'COMMIT;'; } >"$OUT/revert_$STAMP.sql"
        test "$(grep -c '^UPDATE' "$OUT/revert_$STAMP.sql")" -gt 0
        echo "revert file: $OUT/revert_$STAMP.sql"
        ssh mog-prod "$ENTER && APPLY=1 ONLY=$ids $SHELL_CMD" < "$HERE/ob_redate.py" >"$OUT/apply_$STAMP.log" 2>"$OUT/apply_$STAMP.err"
        grep -v '^REVERT>' "$OUT/apply_$STAMP.log"
        grep -q '^COMMITTED' "$OUT/apply_$STAMP.log"
        ;;
    revert)
        file="${2:?revert needs the revert .sql file}"
        ssh mog-prod "$PGENV; psql -h localhost -U odoo -v ON_ERROR_STOP=1 MOG_LIVE -f -" <"$file"
        ;;
    *)
        sed -n '2,8p' "$0"; exit 1
        ;;
esac
