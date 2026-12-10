# READ-ONLY: map excel_lines.csv to receivable move lines on MOG_LIVE.
# Run inside odoo shell (see run_map.sh). Writes /tmp/r3_mapping.csv, then rolls back.
import csv
from collections import Counter, OrderedDict

AML = env['account.move.line']
groups = OrderedDict()
with open('/tmp/r3_excel.csv', newline='') as f:
    for r in csv.DictReader(f):
        groups.setdefault(r['group'], []).append(r)

used, out = set(), []
for g, rows in groups.items():
    picked = []
    for r in rows:
        amt = float(r['amount'])
        cands = AML.search([
            ('move_id.name', '=', r['doc']), ('company_id', '=', 1), ('parent_state', '=', 'posted'),
            ('account_id.account_type', '=', 'asset_receivable'), ('id', 'not in', list(used))], order='id')
        hit = cands.filtered(lambda l: not l.reconciled and abs(l.amount_residual - amt) < 0.005)
        how = 'residual'
        if not hit:
            hit = cands.filtered(lambda l: abs(l.balance - amt) < 0.005)
            how = 'balance_only'
        if len(hit) > 1:
            hit = hit.filtered(lambda l: l.partner_id.name == r['partner']) or hit
        line = hit[:1]
        used.update(line.ids)
        picked.append((r, line, how if line else 'not_found(%d)' % len(cands), len(hit)))

    lines = AML.browse([l.id for _, l, _, _ in picked if l])
    issues = []
    if len(lines) != len(rows) or any(how != 'residual' for _, _, how, _ in picked):
        issues.append('line mismatch')
    if any(lines.mapped('reconciled')):
        issues.append('already reconciled')
    if len(lines.account_id) > 1:
        issues.append('multi account')
    if len({l.partner_id.id for l in lines}) > 1:
        issues.append('multi partner')
    total = round(sum(lines.mapped('amount_residual')), 2)
    if total:
        issues.append('sum %.2f' % total)
    plan = 'RECONCILE' if not issues else ('CROSS' if issues == ['multi partner'] else 'CHECK')
    for r, l, how, ncand in picked:
        out.append(dict(
            r, aml_id=l.id or '', account=l.account_id.code or '', partner_id=l.partner_id.id or '',
            partner_odoo=l.partner_id.name or '', residual=l.amount_residual if l else '',
            full=(l.full_reconcile_id.id or '') if l else '', match=how, ncand=ncand,
            plan=plan, issues=' | '.join(issues)))

with open('/tmp/r3_mapping.csv', 'w', newline='') as f:
    w = csv.DictWriter(f, fieldnames=list(out[0]))
    w.writeheader()
    w.writerows(out)

print('PLAN', Counter({o['group']: o['plan'] for o in out}.values()))
print('ACCOUNTS', Counter(o['account'] for o in out), 'MATCH', Counter(o['match'] for o in out),
      'AMBIGUOUS', sum(o['ncand'] > 1 for o in out))
for o in out:
    if o['plan'] != 'RECONCILE' and (o['group'] != 'OK-SHP-0811' or o['match'] != 'residual'):
        print(o['plan'], o['group'], o['doc'], o['amount'], o['match'], o['residual'], o['partner_id'], o['issues'])
env.cr.rollback()
