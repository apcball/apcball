#!/bin/bash
# Dry-run duplicate-clearing fix on prod (rolled back).
set -e
D=$(cd "$(dirname "$0")" && pwd)
scp -q "$D/pairs.csv" "$D/run_dedup.py" mog-prod:/tmp/
ssh mog-prod "cd /opt/instance1/odoo17 && source /opt/instance1/odoo17-venv/bin/activate && python3 odoo-bin shell -c /etc/instance1.conf -d MOG_LIVE --no-http --log-level=warn 2>&1" <<'PYEOF'
COMMIT = False; CSV = '/tmp/pairs.csv'
exec(compile(open('/tmp/run_dedup.py').read(), 'run_dedup', 'exec'))
PYEOF
