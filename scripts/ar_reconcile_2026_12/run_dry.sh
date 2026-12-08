#!/bin/bash
# Dry-run on prod: copy files, run in odoo shell, everything rolled back.
set -e
D=$(cd "$(dirname "$0")" && pwd)
scp -q "$D/mapping.csv" "$D/run_reconcile.py" mog-prod:/tmp/
ssh mog-prod "cd /opt/instance1/odoo17 && source /opt/instance1/odoo17-venv/bin/activate && python3 odoo-bin shell -c /etc/instance1.conf -d MOG_LIVE --no-http --log-level=warn 2>&1" <<'PYEOF'
PLANS = {'RECONCILE'}; COMMIT = False; CSV = '/tmp/mapping.csv'
exec(compile(open('/tmp/run_reconcile.py').read(), 'run_reconcile', 'exec'))
PYEOF
