# Fix duplicated "Clearing:" moves that split one settlement across two copies.
# Pair = A (platform leg open, customer leg reconciled to invoice)
#      + B (platform leg reconciled to receipt/RD, customer leg open), same ref/amount/partners.
# Per pair: unreconcile B's platform leg, reconcile the freed receipt line(s) with A's
# platform leg, then cancel B (draft -> cancel). 114200 total unchanged.
# Globals: COMMIT (bool), CSV, LOG.
import csv
import json
from datetime import datetime

COMMIT = globals().get('COMMIT', False)
CSV = globals().get('CSV', '/tmp/pairs.csv')
LOG = globals().get('LOG', '/tmp/clearing_dedup_%s.json' % datetime.now().strftime('%Y%m%d_%H%M%S'))

AML = env['account.move.line']
Move = env['account.move']
ar = env['account.account'].search([('code', '=', '114200'), ('company_id', '=', 1)])
DOM = [('account_id', '=', ar.id), ('company_id', '=', 1), ('reconciled', '=', False), ('parent_state', '=', 'posted')]
before_cnt = AML.search_count(DOM)
before_res = sum(AML.search(DOM).mapped('amount_residual'))
max_move = Move.search([], order='id desc', limit=1).id

rows = list(csv.DictReader(open(CSV, newline='')))
res = {'mode': 'COMMIT' if COMMIT else 'DRY', 'pairs': []}
for r in rows:
    g = {'a': r['a_name'], 'b': r['b_name'], 'amt': float(r['amt'])}
    try:
        A = Move.browse(int(r['a_id']))
        B = Move.browse(int(r['b_id']))
        a_plat = AML.browse(int(r['a_plat']))
        b_plat = AML.browse(int(r['b_plat']))
        b_cust = AML.browse(int(r['b_cust']))
        amt = g['amt']
        problems = []
        if A.state != 'posted' or B.state != 'posted':
            problems.append('state %s/%s' % (A.state, B.state))
        if a_plat.reconciled or abs(a_plat.amount_residual - amt) > 0.005:
            problems.append('A platform leg not fully open (%.2f)' % a_plat.amount_residual)
        if not b_plat.reconciled:
            problems.append('B platform leg not reconciled')
        if b_cust.reconciled or abs(b_cust.amount_residual + amt) > 0.005 or b_cust.matched_debit_ids or b_cust.matched_credit_ids:
            problems.append('B customer leg not fully open')
        if B.statement_line_id or B.payment_id:
            problems.append('B linked to statement/payment')
        if problems:
            g['status'] = 'skipped'
            g['why'] = problems
            res['pairs'].append(g)
            continue
        with env.cr.savepoint():
            parts = b_plat.matched_credit_ids
            counter = parts.mapped('credit_move_id')
            if b_plat.matched_debit_ids or abs(sum(parts.mapped('amount')) - amt) > 0.005:
                raise ValueError('B platform partials unexpected: %s' % parts.ids)
            counter_res_before = {l.id: l.amount_residual for l in counter}
            g['receipt'] = counter.mapped('move_id.name')
            g['removed_partials'] = parts.ids
            b_plat.remove_move_reconcile()
            (counter | a_plat).reconcile()
            (counter | a_plat | b_plat).invalidate_recordset()
            if not a_plat.reconciled:
                raise ValueError('A platform leg still open %.2f' % a_plat.amount_residual)
            for l in counter:
                if abs(l.amount_residual - counter_res_before[l.id]) > 0.005:
                    raise ValueError('receipt %s residual %.2f -> %.2f' % (l.move_id.name, counter_res_before[l.id], l.amount_residual))
            B.button_draft()
            B.button_cancel()
            if B.state != 'cancel':
                raise ValueError('B state %s' % B.state)
            g['a_full_reconcile'] = a_plat.full_reconcile_id.id
            g['receipt_reconciled'] = all(counter.mapped('reconciled'))
            g['status'] = 'ok'
    except Exception as e:
        g['status'] = 'error'
        g['why'] = repr(e)[:500]
    res['pairs'].append(g)

env.invalidate_all()
after_cnt = AML.search_count(DOM)
after_res = sum(AML.search(DOM).mapped('amount_residual'))
new_moves = Move.search([('id', '>', max_move)])
res['new_moves'] = [(m.id, m.name, m.move_type, str(m.date)) for m in new_moves]
res.update(open_before=before_cnt, open_after=after_cnt,
           residual_before=round(before_res, 2), residual_after=round(after_res, 2))
summary = {}
for g in res['pairs']:
    summary[g['status']] = summary.get(g['status'], 0) + 1
res['summary'] = summary
res['receipt_not_fully_reconciled'] = [g['receipt'] for g in res['pairs'] if g.get('status') == 'ok' and not g.get('receipt_reconciled')]

if COMMIT:
    env.cr.commit()
else:
    env.cr.rollback()

with open(LOG, 'w') as f:
    json.dump(res, f, ensure_ascii=False, indent=1)
print('MODE', res['mode'], 'SUMMARY', summary)
print('open 114200 lines', before_cnt, '->', after_cnt, '| residual', res['residual_before'], '->', res['residual_after'])
print('NEW MOVES created', len(res['new_moves']), res['new_moves'][:5])
print('receipts not fully reconciled after', res['receipt_not_fully_reconciled'][:10])
print('LOG', LOG)
for g in res['pairs']:
    if g['status'] != 'ok':
        print('NOT_OK', g)
