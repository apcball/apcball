# Map excel_lines.csv (accounting's 215100 deposit reconcile workbook) to prod
# account.move.line ids. READ-ONLY: run in odoo shell, writes mapping.csv only.
# Globals: CSV_IN, CSV_OUT (see run_map.sh).
import csv
from collections import OrderedDict, defaultdict

CSV_IN = globals().get('CSV_IN', '/tmp/excel_lines.csv')
CSV_OUT = globals().get('CSV_OUT', '/tmp/deposit_mapping.csv')
ACC = '215100'
GENERIC_HINTS = {'', 'ล้างยอดค้างไม่อยู่ในทะเบียน'}
# Groups accounting must confirm before we touch them.
HOLD = {'P003': 'Dr > Cr by 3,600 (หักมัดจำเกินรับ) - accounting to check with Sale Co'}
# P004: note says pair 542<->623 and 543<->624, 1,250 left on each deposit.
SPLIT = {'P004': {'IV261100542': 'P004a', 'IV261100623': 'P004a',
                  'IV261100543': 'P004b', 'IV261100624': 'P004b'}}

AML = env['account.move.line']
for a in env['account.account'].search([('code', '=', ACC)]):
    print('ACCOUNT', a.id, a.code, a.name, 'reconcile=', a.reconcile)
base = [('account_id.code', '=', ACC), ('company_id', '=', 1), ('parent_state', '=', 'posted')]

groups = OrderedDict()
with open(CSV_IN, newline='') as f:
    for r in csv.DictReader(f):
        r['amount'] = float(r['amount'])
        sub = SPLIT.get(r['group'], {}).get(r['doc'], r['group'])
        groups.setdefault(sub, []).append(r)

used = set()
out = []


def pick(r, partner_ids):
    dom = base + [('move_id.name', '=', r['doc']), ('id', 'not in', list(used))]
    cands = AML.search(dom, order='id')
    if r['doc'] == 'JV/2611062':
        if partner_ids:
            cands = cands.filtered(lambda l: l.partner_id.id in partner_ids) or cands
        if r['hint'] not in GENERIC_HINTS:
            hit = cands.filtered(lambda l: r['hint'] in (l.name or ''))
            cands = hit or cands
    exact = cands.filtered(lambda l: not l.reconciled and abs(abs(l.amount_residual) - r['amount']) < 0.005)
    # side in Excel is a tie-breaker, not a hard filter: Cr -> residual < 0, Dr -> > 0
    want_neg = r['side'] == 'Cr'
    same_side = exact.filtered(lambda l: (l.amount_residual < 0) == want_neg)
    if same_side:
        return same_side[0], 'residual'
    if exact:
        return exact[0], 'residual_other_side'
    bal = cands.filtered(lambda l: abs(abs(l.balance) - r['amount']) < 0.005)
    if bal:
        return bal[0], 'balance_only'  # already (partly) reconciled -> flag
    return None, 'not_found(%d cand)' % len(cands)


for g, rows in groups.items():
    # partner from non-JV docs first, then used to disambiguate JV/2611062 lines
    partner_ids = set()
    picked = []
    for r in sorted(rows, key=lambda x: x['doc'] == 'JV/2611062'):
        l, how = pick(r, partner_ids)
        if l:
            used.add(l.id)
            if l.partner_id:
                partner_ids.add(l.partner_id.id)
        picked.append((r, l, how))
    lines = [l for _, l, _ in picked if l]
    gsum = round(sum(l.amount_residual for l in lines), 2)
    partners = {l.partner_id.id for l in lines if l.partner_id}
    excel_left = round(sum(r['amount'] for r in rows if r['side'] == 'Cr') - sum(r['amount'] for r in rows if r['side'] == 'Dr'), 2)
    issues = [r['doc'] + ':' + how for r, l, how in picked if how not in ('residual', 'residual_other_side')]
    if any(l.reconciled for l in lines):
        issues.append('already reconciled')
    if len(partners) > 1:
        issues.append('multi partner %s' % sorted(partners))
    no_partner = [l.move_id.name for l in lines if not l.partner_id]
    if no_partner and partners:
        issues.append('no-partner line(s) %s' % no_partner)  # info only
    base_g = g[:4]
    if base_g in HOLD:
        plan = 'HOLD'
        issues.append(HOLD[base_g])
    elif [i for i in issues if not i.startswith('no-partner')]:
        plan = 'CHECK'
    elif abs(gsum) < 0.005:
        plan = 'RECONCILE'
    elif abs(abs(gsum) - abs(excel_left)) < 0.005 and gsum < 0:
        plan = 'PARTIAL'  # deposit (credit) left open = expected
    else:
        plan = 'CHECK'
        issues.append('sum %.2f vs excel left %.2f' % (gsum, excel_left))
    for r, l, how in picked:
        out.append(dict(group=g, kind=r['kind'], partner_excel=r['partner_excel'], side=r['side'],
                        doc=r['doc'], hint=r['hint'], amount_excel=r['amount'],
                        aml_id=l.id if l else '', move_date=str(l.date) if l else '',
                        partner_odoo=l.partner_id.display_name if l else '',
                        balance_odoo=l.balance if l else '', residual_odoo=l.amount_residual if l else '',
                        match=how, group_sum=gsum, excel_left=excel_left,
                        plan=plan, issues=' | '.join(issues)))

with open(CSV_OUT, 'w', newline='') as f:
    w = csv.DictWriter(f, fieldnames=list(out[0]))
    w.writeheader()
    w.writerows(out)

cnt = defaultdict(set)
for o in out:
    cnt[o['plan']].add(o['group'])
open_dom = base + [('reconciled', '=', False)]
print('215100 open lines', AML.search_count(open_dom),
      'residual', round(sum(AML.search(open_dom).mapped('amount_residual')), 2))
print('PLAN', {k: len(v) for k, v in cnt.items()})
for o in out:
    if o['plan'] in ('CHECK', 'HOLD'):
        print(o['plan'], o['group'], o['doc'], o['amount_excel'], o['match'], o['issues'])
print('WROTE', CSV_OUT)
