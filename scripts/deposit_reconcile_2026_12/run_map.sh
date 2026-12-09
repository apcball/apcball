#!/bin/bash
# READ-ONLY on prod: map excel_lines.csv -> deposit_mapping.csv (pulled back here).
set -e
D=$(cd "$(dirname "$0")" && pwd)
scp -q "$D/excel_lines.csv" "$D/map_lines.py" mog-prod:/tmp/
ssh mog-prod "cd /opt/instance1/odoo17 && source /opt/instance1/odoo17-venv/bin/activate && python3 odoo-bin shell -c /etc/instance1.conf -d MOG_LIVE --no-http --log-level=warn 2>&1" <<'PYEOF'
CSV_IN = '/tmp/excel_lines.csv'; CSV_OUT = '/tmp/deposit_mapping.csv'
exec(compile(open('/tmp/map_lines.py').read(), 'map_lines', 'exec'))
env.cr.rollback()
PYEOF
scp -q mog-prod:/tmp/deposit_mapping.csv "$D/deposit_mapping.csv"
