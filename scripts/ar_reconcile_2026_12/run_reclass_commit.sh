#!/bin/bash
# REAL cross-partner reclass run on prod: commits. Backup first.
set -e
D=$(cd "$(dirname "$0")" && pwd)
scp -q "$D/mapping.csv" "$D/run_reclass.py" mog-prod:/tmp/
ssh mog-prod "cd /opt/instance1/odoo17 && source /opt/instance1/odoo17-venv/bin/activate && python3 odoo-bin shell -c /etc/instance1.conf -d MOG_LIVE --no-http --log-level=warn 2>&1" <<'PYEOF'
COMMIT = True; CSV = '/tmp/mapping.csv'; LOG = '/home/mogenit/backups/ar_reclass_commit_20261208.json'
exec(compile(open('/tmp/run_reclass.py').read(), 'run_reclass', 'exec'))
PYEOF
