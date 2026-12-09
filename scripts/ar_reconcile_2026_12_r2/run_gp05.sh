#!/bin/bash
# G-P05: reclass CN2606006 credit (BNK6/26080561) 23839 -> 2151, reconcile with IV260901548.
# Usage: run_gp18.sh dry|commit
set -e
C=False; [ "$1" = commit ] && C=True
D=$(cd "$(dirname "$0")" && pwd)
scp -q "$D/mapping_gp05.csv" "$D/run_r2.py" mog-prod:/tmp/
ssh mog-prod "cd /opt/instance1/odoo17 && source /opt/instance1/odoo17-venv/bin/activate && python3 odoo-bin shell -c /etc/instance1.conf -d MOG_LIVE --no-http --log-level=warn 2>&1" <<PYEOF
COMMIT = $C; CSV = '/tmp/mapping_gp05.csv'; FEE_CODE = '521600'; JV_DATE = '2026-10-31'
RECLASS_TO = 2151; REPAIR = {}; LOG = '/tmp/ar_gp05_$1.json'
JV_REF = 'ย้ายยอดลูกหนี้ระหว่างรหัส ดูโฮม 23839 -> 2151 เพื่อ reconcile CN2606006 (BNK6/26080561) กับ IV260901548'
exec(compile(open('/tmp/run_r2.py').read(), 'run_r2', 'exec'))
PYEOF
