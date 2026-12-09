# AR 114200 round 2 (accounting workbook "ครั้งที่ 2"): reconcile mapping_r2.csv.
# RECONCILE groups: plain reconcile. WRITEOFF groups: JV line 114200 vs FEE account
# for the leftover. RECLASS (G-JV03): JV moves JV/2610108 line on partner 17538 to 244.
# One JV (MISC1, JV_DATE) holds all adjustment lines. Run inside odoo shell.
# Globals: COMMIT, CSV, LOG, JV_DATE, FEE_CODE.
import csv
import json
from collections import OrderedDict
from datetime import datetime

from odoo import fields

COMMIT = globals().get('COMMIT', False)
CSV = globals().get('CSV', '/tmp/mapping_r2.csv')
LOG = globals().get('LOG', '/tmp/ar_r2_%s.json' % datetime.now().strftime('%Y%m%d_%H%M%S'))
JV_DATE = globals().get('JV_DATE', '2026-10-31')
FEE_CODE = globals().get('FEE_CODE', '533201')
RECLASS_TO = globals().get('RECLASS_TO', 244)  # target partner code (244 = ยุ่ยล้ง)
# Over-matched partials (credit RD line matched beyond its amount -> residual flips
# positive and Odoo can't pair it). Remove the partial, add its invoice line back
# into the group, reconcile all together. {group: (partial_id, rd_aml, invoice_aml, invoice_residual_after)}
REPAIR = globals().get('REPAIR') if 'REPAIR' in globals() else {
    'G-Z04': (43812, 199145, 184749, 7180.00),    # RD69080524 vs POS260800149 (kanokrat 2026-09-10)
    'G-JV03': (12855, 99139, 25368, 19660.33),    # RD69020102 vs IV-2514887 (2026-04-27)
}

AML = env['account.move.line']
ar = env['account.account'].search([('code', '=', '114200'), ('company_id', '=', 1)])
fee = env['account.account'].search([('code', '=', FEE_CODE), ('company_id', '=', 1)])
journal = env['account.journal'].search([('code', '=', 'MISC1'), ('company_id', '=', 1)])
assert len(ar) == 1 and len(fee) == 1 and len(journal) == 1

groups = OrderedDict()
for r in csv.DictReader(open(CSV, newline='')):
    groups.setdefault(r['group'], []).append(r)

DOM = [('account_id', '=', ar.id), ('company_id', '=', 1), ('reconciled', '=', False), ('parent_state', '=', 'posted')]
before_cnt = AML.search_count(DOM)
before_res = round(sum(AML.search(DOM).mapped('amount_residual')), 2)
max_move = env['account.move'].search([], order='id desc', limit=1).id
res = {'mode': 'COMMIT' if COMMIT else 'DRY', 'fee': FEE_CODE, 'jv_date': JV_DATE, 'groups': []}

# 1. validate every mapped line (drift check)
ok_groups = OrderedDict()
for g, rows in groups.items():
    probs = []
    amls = AML.browse([int(r['aml_id']) for r in rows])
    for r, l in zip(rows, amls):
        if not l.exists() or l.account_id != ar or l.parent_state != 'posted':
            probs.append('%s bad line' % r['aml_id'])
        elif l.reconciled:
            probs.append('%s already reconciled' % l.move_id.name)
        elif abs(l.amount_residual - float(r['residual'])) > 0.005:
            probs.append('%s residual %.2f != %s' % (l.move_id.name, l.amount_residual, r['residual']))
        elif l.partner_id.id != int(r['partner_id']):
            probs.append('%s partner %s != %s' % (l.move_id.name, l.partner_id.id, r['partner_id']))
    if probs:
        res['groups'].append({'group': g, 'status': 'skipped', 'why': probs})
    else:
        ok_groups[g] = (rows, amls)

# 1b. repair over-matched partials
APR = env['account.partial.reconcile']
for g, (pid, rd, inv, inv_res) in REPAIR.items():
    if g not in ok_groups:
        continue
    p = APR.browse(pid)
    if not p.exists() or {p.debit_move_id.id, p.credit_move_id.id} != {rd, inv}:
        res['groups'].append({'group': g, 'status': 'skipped', 'why': ['partial %s changed' % pid]})
        del ok_groups[g]
        continue
    res.setdefault('removed_partials', []).append({'group': g, 'id': pid, 'debit': p.debit_move_id.id,
                                                  'credit': p.credit_move_id.id, 'amount': p.amount})
    p.unlink()
    il = AML.browse(inv)
    il.invalidate_recordset()
    AML.browse(rd).invalidate_recordset()
    assert abs(il.amount_residual - inv_res) < 0.005, (g, il.amount_residual)
    rows, amls = ok_groups[g]
    ok_groups[g] = (rows, amls | il)

# 2. adjustment JV
jv_lines = []  # (group, key, vals)
for g, (rows, amls) in ok_groups.items():
    plan = rows[0]['plan']
    diff = round(sum(amls.mapped('amount_residual')), 2)
    if plan == 'WRITEOFF' and abs(diff) > 0.005:
        assert abs(diff) < 10, (g, diff)
        pid = int(rows[0]['partner_id'])
        # diff < 0: credit left open -> debit AR, credit fee (and vice versa)
        jv_lines.append((g, 'ar', {'account_id': ar.id, 'partner_id': pid, 'debit': max(-diff, 0), 'credit': max(diff, 0),
                                   'name': 'ตัดเศษค่าธรรมเนียม %s' % g}))
        jv_lines.append((g, 'fee', {'account_id': fee.id, 'partner_id': pid, 'debit': max(diff, 0), 'credit': max(-diff, 0),
                                    'name': 'ตัดเศษค่าธรรมเนียม %s' % g}))
    elif plan == 'RECLASS':
        for r, l in zip(rows, amls):
            if l.partner_id.id != RECLASS_TO:
                amt = l.amount_residual  # -1.79 credit on 17538 -> move to 244
                jv_lines.append((g, 'from', {'account_id': ar.id, 'partner_id': l.partner_id.id, 'debit': max(-amt, 0), 'credit': max(amt, 0),
                                             'name': 'ย้ายยอดลูกหนี้ระหว่างรหัส %s' % g}))
                jv_lines.append((g, 'to', {'account_id': ar.id, 'partner_id': RECLASS_TO, 'debit': max(amt, 0), 'credit': max(-amt, 0),
                                           'name': 'ย้ายยอดลูกหนี้ระหว่างรหัส %s' % g}))

jv = env['account.move']
if jv_lines:
    jv = env['account.move'].create({
        'move_type': 'entry', 'journal_id': journal.id, 'date': JV_DATE, 'company_id': 1,
        'ref': globals().get('JV_REF', 'ตัดเศษค่าธรรมเนียม + ย้ายยอดข้ามรหัส เพื่อ reconcile 114200 (รอบ 2)'),
        'line_ids': [fields.Command.create(v) for _, _, v in jv_lines],
    })
    jv.action_post()
    res['jv'] = {'id': jv.id, 'name': jv.name, 'date': str(jv.date), 'amount': jv.amount_total}
jvl = {}
for (g, key, v), l in zip(jv_lines, jv.line_ids.sorted('id')):
    assert l.account_id.id == v['account_id'] and l.partner_id.id == v['partner_id']
    jvl[(g, key)] = l

# 3. reconcile
for g, (rows, amls) in ok_groups.items():
    plan = rows[0]['plan']
    out = {'group': g, 'plan': plan, 'lines': len(rows)}
    try:
        with env.cr.savepoint():
            if plan == 'RECLASS':
                src = amls.filtered(lambda l: l.partner_id.id != RECLASS_TO)
                sets = [src | jvl[(g, 'from')], (amls - src) | jvl[(g, 'to')]]
            elif (g, 'ar') in jvl:
                sets = [amls | jvl[(g, 'ar')]]
            else:
                sets = [amls]
            for s in sets:
                assert abs(sum(s.mapped('amount_residual'))) < 0.005, (g, sum(s.mapped('amount_residual')))
                s.reconcile()
            allm = sum(sets, AML)
            allm.invalidate_recordset()
            left = [l.move_id.name for l in allm if not l.reconciled]
            out['status'] = 'ok' if not left else 'partial'
            out['full_reconcile_ids'] = allm.mapped('full_reconcile_id').ids
            if left:
                out['open_after'] = left
    except Exception as e:
        out['status'] = 'error'
        out['why'] = repr(e)[:400]
    res['groups'].append(out)

env.invalidate_all()
res['new_moves'] = [(m.id, m.name, m.move_type, str(m.date), m.amount_total)
                    for m in env['account.move'].search([('id', '>', max_move)])]
res.update(open_before=before_cnt, open_after=AML.search_count(DOM),
           residual_before=before_res, residual_after=round(sum(AML.search(DOM).mapped('amount_residual')), 2))
summary = {}
for g in res['groups']:
    summary[g['status']] = summary.get(g['status'], 0) + 1
res['summary'] = summary
bad = [g for g in res['groups'] if g['status'] != 'ok']
if COMMIT and not bad:
    env.cr.commit()
else:
    env.cr.rollback()
    if COMMIT:
        res['mode'] = 'COMMIT_ABORTED'
json.dump(res, open(LOG, 'w'), ensure_ascii=False, indent=1)
print('MODE', res['mode'], 'SUMMARY', summary)
print('open 114200', res['open_before'], '->', res['open_after'], '| residual', res['residual_before'], '->', res['residual_after'])
print('JV', res.get('jv'))
print('NEW MOVES', res['new_moves'])
for g in res['groups']:
    print('GROUP', g['group'], g['status'], g.get('why', ''), g.get('open_after', ''))
print('LOG', LOG)
