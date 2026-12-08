#!/bin/bash
# REAL RUN on prod: commits. Backup first.
set -e
D=$(cd "$(dirname "$0")" && pwd)
scp -q "$D/mapping.csv" "$D/run_reconcile.py" mog-prod:/tmp/
ssh mog-prod "cd /opt/instance1/odoo17 && source /opt/instance1/odoo17-venv/bin/activate && python3 odoo-bin shell -c /etc/instance1.conf -d MOG_LIVE --no-http --log-level=warn 2>&1" <<'PYEOF'
PLANS = {'RECONCILE'}; COMMIT = True; CSV = '/tmp/mapping.csv'; LOG = '/home/mogenit/backups/ar_reconcile_commit_20261208.json'
exec(compile(open('/tmp/run_reconcile.py').read(), 'run_reconcile', 'exec'))
PYEOF
