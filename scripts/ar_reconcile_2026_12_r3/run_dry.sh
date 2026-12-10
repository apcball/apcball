#!/bin/bash
# Dry-run on prod: reconcile inside odoo shell, everything rolled back (COMMIT=False).
set -e
D=$(cd "$(dirname "$0")" && pwd)
scp -q "$D/run_mapping.csv" mog-prod:/tmp/r3_run_mapping.csv
{ echo "PLANS = {'RECONCILE'}; COMMIT = False; CSV = '/tmp/r3_run_mapping.csv'; LOG = '/tmp/r3_dry.json'"; cat "$D/run_reconcile.py"; } |
  ssh mog-prod "cd /opt/instance1/odoo17 && source /opt/instance1/odoo17-venv/bin/activate && python3 odoo-bin shell -c /etc/instance1.conf -d MOG_LIVE --no-http --log-level=warn 2>/dev/null"
scp -q mog-prod:/tmp/r3_dry.json "$D/dryrun_r3_20261210.json"
