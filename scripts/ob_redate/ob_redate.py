# Run inside "odoo shell". Re-dates the late MOGEN_OB receipts with the backdate wizard,
# one picking at a time. Always rolls back unless the environment variable APPLY=1.
import hashlib
import os
from datetime import datetime

USER_ID = 2
LIMIT = datetime(2026, 4, 15)
WIN_LO, WIN_HI = datetime(2026, 3, 31, 0, 50), datetime(2026, 3, 31, 1, 0)
# id: (name, new date in UTC, None = take the picking's own scheduled_date)
TARGETS = {
    15069: ('FG30/FG30/00012', None),
    15070: ('FG30/FG30/00013', None),
    15065: ('FG30/FG30/00008', datetime(2026, 3, 31, 0, 55, 0)),  # needs user approval
}
if os.environ.get('ONLY'):
    keep = {int(x) for x in os.environ['ONLY'].split(',')}
    TARGETS = {k: v for k, v in TARGETS.items() if k in keep}
# NEW_DATE="2026-03-31 00:55:00" (UTC) sets the same date on every selected picking.
if os.environ.get('NEW_DATE'):
    same = datetime.strptime(os.environ['NEW_DATE'], '%Y-%m-%d %H:%M:%S')
    TARGETS = {k: (v[0], same) for k, v in TARGETS.items()}
APPLY = os.environ.get('APPLY') == '1'
cr = env.cr


def q(sql, args):
    cr.execute(sql, args)
    return cr.fetchall()


def digest(rows):
    return hashlib.sha256(repr(rows).encode()).hexdigest()[:16]


def dates(pid):
    """Distinct (field, first, last, rows) for every date the wizard may write."""
    out = {}
    out['picking'] = q("SELECT scheduled_date, date_done FROM stock_picking WHERE id=%s", [pid])[0]
    for key, sql in (
        ('move.date', "SELECT min(date), max(date), count(*) FROM stock_move WHERE picking_id=%s"),
        ('line.date', "SELECT min(l.date), max(l.date), count(*) FROM stock_move_line l "
                      "JOIN stock_move m ON m.id=l.move_id WHERE m.picking_id=%s"),
        ('svl.accounting_date', "SELECT min(s.accounting_date), max(s.accounting_date), count(*) "
                                "FROM stock_valuation_layer s JOIN stock_move m ON m.id=s.stock_move_id "
                                "WHERE m.picking_id=%s"),
        ('svl.create_date', "SELECT min(s.create_date), max(s.create_date), count(*) "
                            "FROM stock_valuation_layer s JOIN stock_move m ON m.id=s.stock_move_id "
                            "WHERE m.picking_id=%s"),
    ):
        out[key] = q(sql, [pid])[0]
    return out


def revert_sql(pid):
    """SQL that restores every date the wizard writes, built from the current values."""
    out = []
    for table, column, source in (
        ('stock_picking', 'scheduled_date', "SELECT id, scheduled_date FROM stock_picking WHERE id=%s"),
        ('stock_picking', 'date_done', "SELECT id, date_done FROM stock_picking WHERE id=%s"),
        ('stock_move', 'date', "SELECT id, date FROM stock_move WHERE picking_id=%s"),
        ('stock_move_line', 'date', "SELECT l.id, l.date FROM stock_move_line l "
                                    "JOIN stock_move m ON m.id=l.move_id WHERE m.picking_id=%s"),
        ('stock_valuation_layer', 'accounting_date',
         "SELECT s.id, s.accounting_date FROM stock_valuation_layer s "
         "JOIN stock_move m ON m.id=s.stock_move_id WHERE m.picking_id=%s"),
    ):
        groups = {}
        for rid, value in q(source + " ORDER BY 1", [pid]):
            groups.setdefault(value, []).append(rid)
        for value, ids in groups.items():
            out.append("UPDATE %s SET %s = %s WHERE id IN (%s);" % (
                table, column, "NULL" if value is None else "'%s'" % value,
                ",".join(map(str, ids))))
    return out


def untouched(pid):
    """Everything that must be identical before and after."""
    return {
        'move': digest(q("SELECT id, state, product_id, product_uom_qty, quantity, location_id, "
                         "location_dest_id, create_date FROM stock_move WHERE picking_id=%s ORDER BY id", [pid])),
        'line': digest(q("SELECT l.id, l.state, l.quantity, l.location_id, l.location_dest_id, l.create_date "
                         "FROM stock_move_line l JOIN stock_move m ON m.id=l.move_id "
                         "WHERE m.picking_id=%s ORDER BY l.id", [pid])),
        'svl': digest(q("SELECT s.id, s.quantity, s.value, s.unit_cost, s.remaining_qty, s.remaining_value, "
                        "s.warehouse_id, s.create_date FROM stock_valuation_layer s "
                        "JOIN stock_move m ON m.id=s.stock_move_id WHERE m.picking_id=%s ORDER BY s.id", [pid])),
        'svl_all_products': q("SELECT count(*), sum(s.quantity), sum(s.value), sum(s.remaining_qty), "
                              "sum(s.remaining_value) FROM stock_valuation_layer s WHERE s.product_id IN "
                              "(SELECT product_id FROM stock_move WHERE picking_id=%s)", [pid])[0],
        'quant': digest(q("SELECT id, product_id, location_id, quantity, reserved_quantity, in_date "
                          "FROM stock_quant WHERE product_id IN "
                          "(SELECT product_id FROM stock_move WHERE picking_id=%s) ORDER BY id", [pid])),
        'state': q("SELECT name, state, partner_id FROM stock_picking WHERE id=%s", [pid])[0],
        'journals': q("SELECT count(*) FROM account_move a JOIN stock_move m ON m.id=a.stock_move_id "
                      "WHERE m.picking_id=%s", [pid])[0][0],
    }


print('DB', cr.dbname, 'APPLY' if APPLY else 'DRY RUN', 'user', env['res.users'].browse(USER_ID).login)
ok = True
for pid, (name, new_date) in TARGETS.items():
    picking = env['stock.picking'].browse(pid)
    new_date = new_date or picking.scheduled_date
    problems = []
    if picking.name != name:
        problems.append('name is %s' % picking.name)
    if picking.state != 'done' or picking.partner_id.name != 'MOGEN_OB':
        problems.append('not a done MOGEN_OB picking')
    if not picking.date_done or picking.date_done < LIMIT:
        problems.append('date_done is not late: %s' % picking.date_done)
    if not (WIN_LO <= new_date < WIN_HI):
        problems.append('new date outside opening window: %s' % new_date)
    if problems:
        print(name, 'SKIPPED:', problems)
        ok = False
        continue
    before, same_before = dates(pid), untouched(pid)
    if same_before['journals']:
        print(name, 'SKIPPED: has journal entries', same_before['journals'])
        ok = False
        continue
    undo = revert_sql(pid)
    for statement in undo:
        print('REVERT>', statement)
    wizard = env['stock.picking.backdate.wiz'].with_user(USER_ID).create(
        {'date': new_date, 'picking_ids': [(6, 0, [pid])]})
    wizard.change_to_backdate()
    env.flush_all()
    cr.precommit.run()
    env.flush_all()
    after, same_after = dates(pid), untouched(pid)
    print('\n===', name, 'id', pid, 'new date (UTC)', new_date)
    for key in before:
        print('  %-20s before %s\n  %-20s after  %s' % (
            key, [str(v) for v in before[key]], '', [str(v) for v in after[key]]))
    changed = [k for k in same_before if same_before[k] != same_after[k]]
    wrong = [k for k in ('move.date', 'line.date', 'svl.accounting_date')
             if after[k][:2] != (new_date, new_date)]
    if tuple(after['picking']) != (new_date, new_date):
        wrong.append('picking')
    if after['svl.create_date'] != before['svl.create_date']:
        wrong.append('svl.create_date changed')
    print('  must-not-change fields altered:', changed or 'none', '| unexpected dates:', wrong or 'none')
    ok = ok and not changed and not wrong
    if not APPLY:
        # Rehearse the revert inside the same transaction.
        cr.execute("SAVEPOINT revert_check")
        for statement in undo:
            cr.execute(statement)
        restored = dates(pid) == before
        cr.execute("ROLLBACK TO SAVEPOINT revert_check")
        print('  revert restores original dates:', restored)
        ok = ok and restored

if APPLY and ok:
    cr.commit()
    print('\nCOMMITTED')
else:
    cr.rollback()
    print('\nROLLED BACK', '(all checks passed)' if ok else '(CHECK FAILURES ABOVE)')
