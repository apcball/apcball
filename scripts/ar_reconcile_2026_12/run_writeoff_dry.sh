#!/bin/bash
# Dry-run write-off round on prod (rolled back). For real run: COMMIT = True + LOG under /home/mogenit/backups.
set -e
D=$(cd "$(dirname "$0")" && pwd)
scp -q "$D/mapping.csv" "$D/run_writeoff.py" mog-prod:/tmp/
ssh mog-prod "cd /opt/instance1/odoo17 && source /opt/instance1/odoo17-venv/bin/activate && python3 odoo-bin shell -c /etc/instance1.conf -d MOG_LIVE --no-http --log-level=warn 2>&1" <<'PYEOF'
COMMIT = False; CSV = '/tmp/mapping.csv'
exec(compile(open('/tmp/run_writeoff.py').read(), 'run_writeoff', 'exec'))
PYEOF
