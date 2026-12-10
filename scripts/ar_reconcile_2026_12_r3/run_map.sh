#!/bin/bash
# READ-ONLY on prod: map excel_lines.csv -> mapping.csv (pulled back here).
# map_lines.py is piped to odoo shell and ends with a rollback.
set -e
D=$(cd "$(dirname "$0")" && pwd)
scp -q "$D/excel_lines.csv" mog-prod:/tmp/r3_excel.csv
ssh mog-prod "cd /opt/instance1/odoo17 && source /opt/instance1/odoo17-venv/bin/activate && python3 odoo-bin shell -c /etc/instance1.conf -d MOG_LIVE --no-http --log-level=warn 2>&1" < "$D/map_lines.py"
scp -q mog-prod:/tmp/r3_mapping.csv "$D/mapping.csv"
