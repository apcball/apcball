# Accounting request "ขอให้บอลทำ JV.xlsx" (ทางเลือก B, Shopee duplicate clearings):
# one JV dated 31.10.69, all lines 114200 (Dr customer / Cr Shopee), then reconcile
# each JV line with its target line from jv_plan.csv (target_aml).
# Globals: COMMIT (bool), CSV, LOG, JV_DATE.
import csv
import json
from datetime import datetime

from odoo import fields

COMMIT = globals().get('COMMIT', False)
CSV = globals().get('CSV', '/tmp/jv_plan.csv')
LOG = globals().get('LOG', '/tmp/shopee_jv_%s.json' % datetime.now().strftime('%Y%m%d_%H%M%S'))
JV_DATE = globals().get('JV_DATE', '2026-10-31')

AML = env['account.move.line']
Move = env['account.move']
ar = env['account.account'].search([('code', '=', '114200'), ('company_id', '=', 1)])
journal = env['account.journal'].search([('code', '=', 'MISC1'), ('company_id', '=', 1)])
assert len(ar) == 1 and len(journal) == 1

rows = list(csv.DictReader(open(CSV, newline='')))
DOM = [('account_id', '=', ar.id), ('company_id', '=', 1), ('reconciled', '=', False), ('parent_state', '=', 'posted')]
before_cnt = AML.search_count(DOM)
before_res = sum(AML.search(DOM).mapped('amount_residual'))
max_move = Move.search([], order='id desc', limit=1).id
res = {'mode': 'COMMIT' if COMMIT else 'DRY', 'rows': []}

# validate every target before writing anything; abort whole run on any drift
problems = []
for r in rows:
    t = AML.browse(int(r['target_aml']))
    if not t.exists() or t.reconciled or t.account_id != ar or t.parent_state != 'posted':
        problems.append('row %s target %s not open/114200' % (r['no'], r['target_aml']))
    elif abs(t.amount_residual - float(r['target_residual'])) > 0.005:
        problems.append('row %s target residual %.2f != %s' % (r['no'], t.amount_residual, r['target_residual']))
assert round(sum(float(r['debit']) for r in rows), 2) == round(sum(float(r['credit']) for r in rows), 2)
if problems:
    res['aborted'] = problems
    print('ABORTED', problems)
else:
    cmds = []
    for r in rows:
        t = AML.browse(int(r['target_aml']))
        cmds.append(fields.Command.create({
            'account_id': ar.id, 'partner_id': t.partner_id.id, 'name': r['label'],
            'debit': float(r['debit']), 'credit': float(r['credit'])}))
    jv = Move.create({
        'move_type': 'entry', 'journal_id': journal.id, 'date': JV_DATE, 'company_id': 1,
        'ref': 'แก้ Clearing ซ้ำ Shopee (ทางเลือก B) — ล้างเครดิตค้างลูกค้า / Dr ค้าง Shopee',
        'line_ids': cmds,
    })
    jv.action_post()
    res['jv'] = {'id': jv.id, 'name': jv.name, 'date': str(jv.date), 'lines': len(jv.line_ids), 'amount_total': jv.amount_total}

    for r in rows:
        g = {'no': r['no'], 'side': r['side'], 'target': r['target_aml'], 'expect': r['expect']}
        t = AML.browse(int(r['target_aml']))
        try:
            d, c = float(r['debit']), float(r['credit'])
            jl = jv.line_ids.filtered(lambda l, r=r, t=t, d=d, c=c: l.name == r['label'] and l.partner_id == t.partner_id
                                      and abs(l.debit - d) < 0.005 and abs(l.credit - c) < 0.005 and not l.reconciled)
            jl = jl[:1]
            if not jl:
                raise ValueError('JV line not found')
            with env.cr.savepoint():
                (jl | t).reconcile()
                (jl | t).invalidate_recordset()
                if not jl.reconciled:
                    raise ValueError('JV line still open %.2f' % jl.amount_residual)
                if r['expect'] == 'full' and not t.reconciled:
                    raise ValueError('target still open %.2f' % t.amount_residual)
                g['jv_line'] = jl.id
                g['target_residual_after'] = round(t.amount_residual, 2)
                g['status'] = 'ok'
        except Exception as e:
            g['status'] = 'error'
            g['why'] = repr(e)[:400]
        res['rows'].append(g)

env.invalidate_all()
after_cnt = AML.search_count(DOM)
after_res = sum(AML.search(DOM).mapped('amount_residual'))
res['new_moves'] = [(m.id, m.name, str(m.date)) for m in Move.search([('id', '>', max_move)])]
res.update(open_before=before_cnt, open_after=after_cnt,
           residual_before=round(before_res, 2), residual_after=round(after_res, 2))
summary = {}
for g in res['rows']:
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
print('NEW MOVES', res['new_moves'])
print('LOG', LOG)
for g in res['rows']:
    if g['status'] != 'ok' or g['expect'] == 'partial':
        print('NOTE', g)
