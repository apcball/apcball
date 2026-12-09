# Reconcile 215100 deposit groups from deposit_mapping.csv on MOG_LIVE.
# Run inside odoo shell: set PLANS / COMMIT / CSV globals, then run this file
# (see run_dry.sh). COMMIT=False -> everything rolled back at the end (dry-run).
import csv
import json
from collections import OrderedDict
from datetime import datetime

PLANS = globals().get('PLANS', {'RECONCILE', 'PARTIAL'})
COMMIT = globals().get('COMMIT', False)
CSV = globals().get('CSV', '/tmp/deposit_mapping.csv')
LOG = globals().get('LOG', '/tmp/deposit_reconcile_%s.json' % datetime.now().strftime('%Y%m%d_%H%M%S'))

AML = env['account.move.line']
groups = OrderedDict()
with open(CSV, newline='') as f:
    for r in csv.DictReader(f):
        if r['plan'] in PLANS:
            groups.setdefault(('215100', r['group']), []).append(r)

res = {'mode': 'COMMIT' if COMMIT else 'DRY', 'groups': []}
DOM = [('account_id.code', '=', '215100'), ('company_id', '=', 1),
       ('reconciled', '=', False), ('parent_state', '=', 'posted')]
before_cnt = AML.search_count(DOM)
before_res = sum(AML.search(DOM).mapped('amount_residual'))
max_move = env['account.move'].search([], order='id desc', limit=1).id

for (sheet, grp), rows in groups.items():
    g = {'sheet': sheet, 'group': grp, 'lines': len(rows)}
    try:
        ids = [int(r['aml_id']) for r in rows]
        amls = AML.browse(ids)
        problems = []
        if len(set(ids)) != len(ids):
            problems.append('duplicate aml')
        for r, l in zip(rows, amls):
            if not l.exists():
                problems.append('%s missing' % r['aml_id'])
            elif l.reconciled:
                problems.append('%s already reconciled' % l.move_id.name)
            elif abs(l.amount_residual - float(r['residual_odoo'])) > 0.005:
                problems.append('%s residual drift %.2f != mapped %s' % (l.move_id.name, l.amount_residual, r['residual_odoo']))
            elif l.account_id.code != '215100' or l.company_id.id != 1 or l.parent_state != 'posted':
                problems.append('%s bad account/company/state' % l.move_id.name)
        gsum = sum(amls.mapped('amount_residual'))
        expect = 0.0 if rows[0]['plan'] == 'RECONCILE' else float(rows[0]['group_sum'])
        if not problems and abs(gsum - expect) > 0.005:
            problems.append('group sum %.2f != expected %.2f' % (gsum, expect))
        if problems:
            g['status'] = 'skipped'
            g['why'] = problems
        else:
            with env.cr.savepoint():
                amls.reconcile()
                amls.invalidate_recordset()
                left = [l.move_id.name for l in amls if not l.reconciled or abs(l.amount_residual) > 0.005]
                g['full_reconcile_ids'] = amls.mapped('full_reconcile_id').ids
                g['partial_ids'] = (amls.mapped('matched_debit_ids') | amls.mapped('matched_credit_ids')).ids
                left_amt = round(sum(amls.mapped('amount_residual')), 2)
                g['left_after'] = left_amt
                if rows[0]['plan'] == 'PARTIAL':
                    g['status'] = 'ok' if abs(left_amt - expect) < 0.005 else 'partial_mismatch'
                else:
                    g['status'] = 'partial' if left else 'ok'
                if left:
                    g['open_after'] = left
    except Exception as e:
        g['status'] = 'error'
        g['why'] = repr(e)[:500]
    res['groups'].append(g)

env.invalidate_all()
after_cnt = AML.search_count(DOM)
after_res = sum(AML.search(DOM).mapped('amount_residual'))
new_moves = env['account.move'].search([('id', '>', max_move)])
res['new_moves'] = [(m.id, m.name, m.move_type, str(m.date), m.amount_total) for m in new_moves]
res.update(open_before=before_cnt, open_after=after_cnt,
           residual_before=round(before_res, 2), residual_after=round(after_res, 2))
summary = {}
for g in res['groups']:
    summary[g['status']] = summary.get(g['status'], 0) + 1
res['summary'] = summary

if COMMIT:
    env.cr.commit()
else:
    env.cr.rollback()

with open(LOG, 'w') as f:
    json.dump(res, f, ensure_ascii=False, indent=1)
print('MODE', res['mode'], 'SUMMARY', summary)
print('open 215100 lines', before_cnt, '->', after_cnt, '| residual', res['residual_before'], '->', res['residual_after'])
print('NEW MOVES created', len(res['new_moves']), res['new_moves'][:10])
print('LOG', LOG)
for g in res['groups']:
    if g['status'] != 'ok':
        print('NOT_OK', g)
