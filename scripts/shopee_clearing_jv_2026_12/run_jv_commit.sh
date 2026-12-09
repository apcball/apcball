#!/bin/bash
# REAL Shopee clearing JV run on prod: commits. Backup first.
set -e
D=$(cd "$(dirname "$0")" && pwd)
scp -q "$D/jv_plan.csv" "$D/run_jv.py" mog-prod:/tmp/
ssh mog-prod "cd /opt/instance1/odoo17 && source /opt/instance1/odoo17-venv/bin/activate && python3 odoo-bin shell -c /etc/instance1.conf -d MOG_LIVE --no-http --log-level=warn 2>&1" <<'PYEOF'
COMMIT = True; CSV = '/tmp/jv_plan.csv'; LOG = '/home/mogenit/backups/shopee_jv_commit_20261209.json'
exec(compile(open('/tmp/run_jv.py').read(), 'run_jv', 'exec'))
PYEOF
