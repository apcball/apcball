#!/bin/bash
# REAL RUN on prod: full dump of MOG_LIVE first, then reconcile and commit.
set -e
D=$(cd "$(dirname "$0")" && pwd)
STAMP=$(date +%Y%m%d_%H%M%S)
DUMPFILE=/home/mogenit/backups/MOG_LIVE_pre_ar_r3_$STAMP.dump
LOGFILE=/home/mogenit/backups/ar_r3_commit_$STAMP.json
ssh mog-prod 'set -e; PW=$(grep -E "^db_password" /etc/instance1.conf); export PGPASSWORD="${PW##*= }"; pg_dump -h localhost -U odoo -Fc MOG_LIVE -f '"$DUMPFILE"'; pg_restore -l '"$DUMPFILE"' | grep -c "TABLE DATA"; ls -lh '"$DUMPFILE"
echo "BACKUP $DUMPFILE"
scp -q "$D/run_mapping.csv" mog-prod:/tmp/r3_run_mapping.csv
{ echo "PLANS = {'RECONCILE'}; COMMIT = True; CSV = '/tmp/r3_run_mapping.csv'; LOG = '$LOGFILE'"; cat "$D/run_reconcile.py"; } |
  ssh mog-prod "cd /opt/instance1/odoo17 && source /opt/instance1/odoo17-venv/bin/activate && python3 odoo-bin shell -c /etc/instance1.conf -d MOG_LIVE --no-http --log-level=warn 2>/dev/null"
scp -q "mog-prod:$LOGFILE" "$D/"
