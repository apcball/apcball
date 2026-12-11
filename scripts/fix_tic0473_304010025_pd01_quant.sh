#!/usr/bin/env bash
# TIC/2026/12/0473 step 2: 304010025 (product 9672) PD01/Stock quant 88312 3 -> 0 (user decision 2026-12-11),
# after the PRECUTOFF-ADJ row was deleted (move ledger PD01 = 0).
# Quant holds reserved 1 for MOF261100045-002 (move 386129, ML 366242): unreserve it first via ORM _do_unreserve,
# then set quant quantity 0 by SQL (no inventory move / SVL: the ledger is already 0).
# Modes: dry (backup, run, rollback) | apply (commit).
# Undo: restore quant 88312 qty 3 / reserved 1 and run Check Availability on MOF261100045-002.
set -euo pipefail
MODE="${1:-dry}"
case "$MODE" in dry|apply) ;; *) echo "usage: $0 dry|apply" >&2; exit 2;; esac
REMOTE_ENV='PW=$(grep -E "^db_password" /etc/instance1.conf); export PGPASSWORD="${PW#*= }"'
STAMP=$(date +%Y%m%d_%H%M%S)
ssh mog-prod "$REMOTE_ENV; mkdir -p ~/db_backups && psql -h localhost -U odoo MOG_LIVE -At -c \"COPY (SELECT 'quant', row_to_json(q)::text FROM stock_quant q WHERE id=88312 UNION ALL SELECT 'move', row_to_json(m)::text FROM stock_move m WHERE id=386129 UNION ALL SELECT 'ml', row_to_json(l)::text FROM stock_move_line l WHERE move_id=386129) TO STDOUT\" > ~/db_backups/tic0473_quant_${STAMP}.tsv && wc -l ~/db_backups/tic0473_quant_${STAMP}.tsv"

ssh mog-prod "cd /opt/instance1/odoo17 && source /opt/instance1/odoo17-venv/bin/activate && python3 odoo-bin shell -c /etc/instance1.conf -d MOG_LIVE --no-http 2>/dev/null" <<PYEOF
MODE = "$MODE"
cr = env.cr
cr.execute("select system_identifier from pg_control_system()")
assert cr.fetchone()[0] == 7576184105925921775, "not prod"
q = env['stock.quant'].browse(88312)
assert q.product_id.id == 9672 and q.location_id.id == 92 and q.quantity == 3 and q.reserved_quantity == 1, (q.quantity, q.reserved_quantity)
m = env['stock.move'].browse(386129)
assert m.reference == 'MOF261100045-002' and m.state == 'assigned'
m._do_unreserve()
env.flush_all()
cr.execute("UPDATE stock_quant SET quantity=0, write_date=now() AT TIME ZONE 'UTC' WHERE id=88312")
env.invalidate_all()
cr.execute("select quantity, reserved_quantity from stock_quant where id=88312"); print('QUANT', cr.fetchone())
cr.execute("select state, quantity from stock_move where id=386129"); print('MOVE', cr.fetchone())
cr.execute("select count(*) from stock_move_line where move_id=386129 and state not in ('done','cancel')"); print('OPEN_ML', cr.fetchone())
cr.execute("""select sum(case when location_dest_id=92 then quantity else -quantity end) from stock_move_line
 where product_id=9672 and state='done' and (location_id=92 or location_dest_id=92) and location_id<>location_dest_id"""); print('LEDGER', cr.fetchone())
if MODE == 'apply':
    cr.commit(); print('COMMITTED')
else:
    cr.rollback(); print('ROLLED BACK')
PYEOF
