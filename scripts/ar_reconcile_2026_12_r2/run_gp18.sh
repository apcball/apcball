#!/bin/bash
# G-P18: reclass BNK6/26110428 credit 23343 -> 264, reconcile with IV260901594.
# Usage: run_gp18.sh dry|commit
set -e
C=False; [ "$1" = commit ] && C=True
D=$(cd "$(dirname "$0")" && pwd)
scp -q "$D/mapping_gp18.csv" "$D/run_r2.py" mog-prod:/tmp/
ssh mog-prod "cd /opt/instance1/odoo17 && source /opt/instance1/odoo17-venv/bin/activate && python3 odoo-bin shell -c /etc/instance1.conf -d MOG_LIVE --no-http --log-level=warn 2>&1" <<PYEOF
COMMIT = $C; CSV = '/tmp/mapping_gp18.csv'; FEE_CODE = '521600'; JV_DATE = '2026-10-31'
RECLASS_TO = 264; REPAIR = {}; LOG = '/tmp/ar_gp18_$1.json'
JV_REF = 'ย้ายยอดลูกหนี้ระหว่างรหัส เอเชี่ยนวัสดุ 23343 -> 264 เพื่อ reconcile IV260901594 กับ CN2609100 (BNK6/26110428)'
exec(compile(open('/tmp/run_r2.py').read(), 'run_r2', 'exec'))
PYEOF
