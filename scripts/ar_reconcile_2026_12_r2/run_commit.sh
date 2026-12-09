#!/bin/bash
# commit on prod (dry = rollback). Set FEE_CODE / JV_DATE below after accounting confirms.
set -e
D=$(cd "$(dirname "$0")" && pwd)
scp -q "$D/mapping_r2.csv" "$D/run_r2.py" mog-prod:/tmp/
ssh mog-prod "cd /opt/instance1/odoo17 && source /opt/instance1/odoo17-venv/bin/activate && python3 odoo-bin shell -c /etc/instance1.conf -d MOG_LIVE --no-http --log-level=warn 2>&1" <<'PYEOF'
COMMIT = True; CSV = '/tmp/mapping_r2.csv'; FEE_CODE = '521600'; JV_DATE = '2026-10-31'
exec(compile(open('/tmp/run_r2.py').read(), 'run_r2', 'exec'))
PYEOF
