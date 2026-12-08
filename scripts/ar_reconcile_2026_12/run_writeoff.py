# Write-off round: one adjustment JV (114200 vs 521600 ส่วนลดจ่าย) for the
# WRITEOFF groups in mapping.csv, then reconcile each group with its JV line.
# Globals: COMMIT (bool), CSV, LOG, JV_DATE, PLANS.
import csv
import json
from collections import OrderedDict
from datetime import datetime

from odoo import fields

PLANS = globals().get('PLANS', {'WRITEOFF'})
COMMIT = globals().get('COMMIT', False)
CSV = globals().get('CSV', '/tmp/mapping.csv')
LOG = globals().get('LOG', '/tmp/ar_writeoff_%s.json' % datetime.now().strftime('%Y%m%d_%H%M%S'))
JV_DATE = globals().get('JV_DATE', '2026-10-31')
MAX_DIFF = 5.0

AML = env['account.move.line']
company = env['res.company'].browse(1)
ar = env['account.account'].search([('code', '=', '114200'), ('company_id', '=', 1)])
wo = env['account.account'].search([('code', '=', '521600'), ('company_id', '=', 1)])
journal = env['account.journal'].search([('code', '=', 'MISC1'), ('company_id', '=', 1)])
assert len(ar) == 1 and len(wo) == 1 and len(journal) == 1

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
ready = []  # (g, amls, diff)
for (sheet, grp), rows in groups.items():
    g = {'sheet': sheet, 'group': grp, 'lines': len(rows)}
    ids = [int(r['aml_id']) for r in rows]
    amls = AML.browse(ids)
    problems = []
    for r, l in zip(rows, amls):
        if not l.exists():
            problems.append('%s missing' % r['aml_id'])
        elif l.reconciled:
            problems.append('%s already reconciled' % l.move_id.name)
        elif abs(l.amount_residual - float(r['amount_excel'])) > 0.005:
            problems.append('%s residual %.2f != %s' % (l.move_id.name, l.amount_residual, r['amount_excel']))
        elif l.account_id != ar or l.parent_state != 'posted':
            problems.append('%s bad account/state' % l.move_id.name)
    if not problems:
        diff = round(sum(amls.mapped('amount_residual')), 2)
        if abs(diff - float(rows[0]['group_sum'])) > 0.005:
            problems.append('group sum %.2f != excel %s' % (diff, rows[0]['group_sum']))
        elif not (0.005 <= abs(diff) <= MAX_DIFF):
            problems.append('diff %.2f out of range' % diff)
        elif len(amls.partner_id) != 1:
            problems.append('partners %s' % amls.partner_id.ids)
    if problems:
        g['status'] = 'skipped'
        g['why'] = problems
        res['groups'].append(g)
    else:
        g['diff'] = diff
        ready.append((g, amls, diff))

jv = env['account.move']
if ready:
    line_cmds = []
    for g, amls, diff in ready:
        label = 'ตัดเศษ reconcile %s %s' % (g['sheet'], g['group'])
        partner = amls.partner_id.id
        # AR line cancels the leftover residual; contra goes to 521600
        line_cmds.append(fields.Command.create({
            'account_id': ar.id, 'partner_id': partner, 'name': label,
            'debit': -diff if diff < 0 else 0.0, 'credit': diff if diff > 0 else 0.0}))
        line_cmds.append(fields.Command.create({
            'account_id': wo.id, 'partner_id': partner, 'name': label,
            'debit': diff if diff > 0 else 0.0, 'credit': -diff if diff < 0 else 0.0}))
    jv = env['account.move'].create({
        'move_type': 'entry', 'journal_id': journal.id, 'date': JV_DATE,
        'company_id': company.id,
        'ref': 'ตัดเศษผลต่างลูกหนี้ ≤5 บาท จาก reconcile 114200 (หลัง JV/2610108) เข้า 521600 ส่วนลดจ่าย',
        'line_ids': line_cmds,
    })
    jv.action_post()
    res['jv'] = {'id': jv.id, 'name': jv.name, 'date': str(jv.date), 'amount_total': jv.amount_total}

    for g, amls, diff in ready:
        label = 'ตัดเศษ reconcile %s %s' % (g['sheet'], g['group'])
        jl = jv.line_ids.filtered(lambda l: l.account_id == ar and l.name == label)
        try:
            assert len(jl) == 1
            allm = amls | jl
            with env.cr.savepoint():
                allm.reconcile()
                allm.invalidate_recordset()
                left = [l.move_id.name for l in allm if not l.reconciled]
                g['jv_line_id'] = jl.id
                g['full_reconcile_ids'] = allm.mapped('full_reconcile_id').ids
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
           residual_before=round(before_res, 2), residual_after=round(after_res, 2),
           writeoff_total=round(sum(d for _, _, d in ready), 2))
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
print('JV', res.get('jv'), 'writeoff_total', res['writeoff_total'])
print('open 114200 lines', before_cnt, '->', after_cnt, '| residual', res['residual_before'], '->', res['residual_after'])
print('NEW MOVES created', len(res['new_moves']), res['new_moves'][:5])
print('LOG', LOG)
for g in res['groups']:
    if g['status'] != 'ok':
        print('NOT_OK', g)
