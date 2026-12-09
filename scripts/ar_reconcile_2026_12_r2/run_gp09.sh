#!/bin/bash
# G-P09 option A: remove partial 59770 (IV260900811 <-> BNK6/26110587 3,886.20), reclass CN2608028 credit (BNK6/26110556) 23839 -> 2151, reconcile IV260900811 <-> CN in full.
# Usage: run_gp18.sh dry|commit
set -e
C=False; [ "$1" = commit ] && C=True
D=$(cd "$(dirname "$0")" && pwd)
scp -q "$D/mapping_gp09.csv" "$D/run_r2.py" mog-prod:/tmp/
ssh mog-prod "cd /opt/instance1/odoo17 && source /opt/instance1/odoo17-venv/bin/activate && python3 odoo-bin shell -c /etc/instance1.conf -d MOG_LIVE --no-http --log-level=warn 2>&1" <<PYEOF
COMMIT = $C; CSV = '/tmp/mapping_gp09.csv'; FEE_CODE = '521600'; JV_DATE = '2026-10-31'
RECLASS_TO = 2151; REPAIR = {'G-P09': (59770, 251322, 201759, 9305.08)}; LOG = '/tmp/ar_gp09_$1.json'
JV_REF = 'ย้ายยอดลูกหนี้ระหว่างรหัส ดูโฮม 23839 -> 2151 เพื่อ reconcile CN2608028 (BNK6/26110556) กับ IV260900811'
exec(compile(open('/tmp/run_r2.py').read(), 'run_r2', 'exec'))
PYEOF
