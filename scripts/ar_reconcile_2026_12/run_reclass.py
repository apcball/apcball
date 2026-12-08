# Cross-partner round: one reclass JV inside 114200 that moves each non-target
# partner's net residual to the group's target partner (largest debit holder,
# i.e. the invoice/branch code), then reconcile per (group, partner).
# Globals: COMMIT (bool), CSV, LOG, JV_DATE, PLANS.
import csv
import json
from collections import OrderedDict, defaultdict
from datetime import datetime

from odoo import fields

PLANS = globals().get('PLANS', {'DECIDE_cross_partner'})
COMMIT = globals().get('COMMIT', False)
CSV = globals().get('CSV', '/tmp/mapping.csv')
LOG = globals().get('LOG', '/tmp/ar_reclass_%s.json' % datetime.now().strftime('%Y%m%d_%H%M%S'))
JV_DATE = globals().get('JV_DATE', '2026-10-31')

AML = env['account.move.line']
ar = env['account.account'].search([('code', '=', '114200'), ('company_id', '=', 1)])
journal = env['account.journal'].search([('code', '=', 'MISC1'), ('company_id', '=', 1)])
assert len(ar) == 1 and len(journal) == 1

groups = OrderedDict()
with open(CSV, newline='') as f:
    for r in csv.DictReader(f):
        if r['plan'] in PLANS:
            groups.setdefault((r['sheet'], r['group']), []).append(r)

DOM = [('account_id', '=', ar.id), ('company_id', '=', 1),
       ('reconciled', '=', False), ('parent_state', '=', 'posted')]
before_cnt = AML.search_count(DOM)
before_res = sum(AML.search(DOM).mapped('amount_residual'))
max_move = env['account.move'].search([], order='id desc', limit=1).id

res = {'mode': 'COMMIT' if COMMIT else 'DRY', 'groups': []}
ready = []  # (g, by_partner{pid: amls}, target, moves[(pid, net)])
for (sheet, grp), rows in groups.items():
    g = {'sheet': sheet, 'group': grp, 'lines': len(rows)}
    amls = AML.browse([int(r['aml_id']) for r in rows])
    problems = []
    for r, l in zip(rows, amls):
        if not l.exists():
            problems.append('%s missing' % r['aml_id'])
        elif l.reconciled:
            problems.append('%s already reconciled' % l.move_id.name)
        elif abs(l.amount_residual - float(r['amount_excel'])) > 0.005:
            problems.append('%s residual %.2f != %s' % (l.move_id.name, l.amount_residual, r['amount_excel']))
        elif l.account_id != ar or l.parent_state != 'posted' or not l.partner_id:
            problems.append('%s bad account/state/partner' % l.move_id.name)
    if not problems and abs(sum(amls.mapped('amount_residual'))) > 0.005:
        problems.append('group sum %.2f' % sum(amls.mapped('amount_residual')))
    if problems:
        g['status'] = 'skipped'
        g['why'] = problems
        res['groups'].append(g)
        continue
    by_p = defaultdict(lambda: AML)
    for l in amls:
        by_p[l.partner_id.id] |= l
    debit_by_p = {p: sum(x for x in ls.mapped('amount_residual') if x > 0) for p, ls in by_p.items()}
    target = max(debit_by_p, key=lambda p: (debit_by_p[p], -p))
    moves = []
    for p, ls in by_p.items():
        net = round(sum(ls.mapped('amount_residual')), 2)
        if p != target and abs(net) >= 0.005:
            moves.append((p, net))
    g['target_partner'] = target
    g['moves'] = moves
    ready.append((g, dict(by_p), target, moves))


def label(g, p):
    return 'ย้ายยอด reconcile %s %s partner %s' % (g['sheet'], g['group'], p)


jv = env['account.move']
cmds = []
for g, by_p, target, moves in ready:
    for p, net in moves:
        # zero partner p: opposite of its net; push the same amount onto target
        cmds.append(fields.Command.create({
            'account_id': ar.id, 'partner_id': p, 'name': label(g, p),
            'debit': -net if net < 0 else 0.0, 'credit': net if net > 0 else 0.0}))
        cmds.append(fields.Command.create({
            'account_id': ar.id, 'partner_id': target, 'name': label(g, target) + ' from %s' % p,
            'debit': net if net > 0 else 0.0, 'credit': -net if net < 0 else 0.0}))
if cmds:
    jv = env['account.move'].create({
        'move_type': 'entry', 'journal_id': journal.id, 'date': JV_DATE, 'company_id': 1,
        'ref': 'ย้ายยอดลูกหนี้ระหว่างรหัส (ชื่อเดียวกัน/สาขา) เพื่อ reconcile 114200 (หลัง JV/2610108)',
        'line_ids': cmds,
    })
    jv.action_post()
    res['jv'] = {'id': jv.id, 'name': jv.name, 'date': str(jv.date),
                 'lines': len(jv.line_ids), 'amount_total': jv.amount_total}

for g, by_p, target, moves in ready:
    try:
        with env.cr.savepoint():
            fr = []
            for p, ls in by_p.items():
                jl = jv.line_ids.filtered(lambda l, p=p: l.partner_id.id == p and l.name.startswith(label(g, p)))
                allm = ls | jl
                if abs(sum(allm.mapped('amount_residual'))) > 0.005:
                    raise ValueError('partner %s subgroup sum %.2f' % (p, sum(allm.mapped('amount_residual'))))
                allm.reconcile()
                allm.invalidate_recordset()
                left = [l.move_id.name for l in allm if not l.reconciled]
                if left:
                    raise ValueError('partner %s left open %s' % (p, left))
                fr += allm.mapped('full_reconcile_id').ids
            g['full_reconcile_ids'] = fr
            g['status'] = 'ok'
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
print('JV', res.get('jv'))
print('open 114200 lines', before_cnt, '->', after_cnt, '| residual', res['residual_before'], '->', res['residual_after'])
print('NEW MOVES created', len(res['new_moves']), res['new_moves'][:5])
print('LOG', LOG)
for g in res['groups']:
    if g['status'] != 'ok':
        print('NOT_OK', g)
