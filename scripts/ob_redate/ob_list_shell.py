# Run inside "odoo shell". Read-only list of late MOGEN_OB pickings.
cr = env.cr
cr.rollback()
cr.execute("SET TRANSACTION READ ONLY")
cr.execute("""
SELECT p.id, p.name, p.origin, p.state, p.scheduled_date, p.date_done,
       (SELECT count(*) FROM stock_move m WHERE m.picking_id = p.id AND m.state = 'done') AS moves,
       (SELECT sum(m.quantity) FROM stock_move m WHERE m.picking_id = p.id AND m.state = 'done') AS qty,
       (SELECT count(*) FROM stock_valuation_layer s JOIN stock_move m ON m.id = s.stock_move_id
         WHERE m.picking_id = p.id) AS svl,
       (SELECT round(sum(s.value)::numeric, 2) FROM stock_valuation_layer s
          JOIN stock_move m ON m.id = s.stock_move_id WHERE m.picking_id = p.id) AS value,
       (SELECT count(*) FROM account_move a JOIN stock_move m ON m.id = a.stock_move_id
         WHERE m.picking_id = p.id) AS journals
FROM stock_picking p JOIN res_partner pt ON pt.id = p.partner_id
WHERE pt.name = 'MOGEN_OB' AND p.state <> 'cancel'
  AND (p.state <> 'done' OR p.date_done >= timestamp '2026-03-31 02:00')
ORDER BY p.name
""")
print('DB', cr.dbname, '(read-only, times in UTC)')
print([d[0] for d in cr.description])
rows = cr.fetchall()
for r in rows:
    print([str(v) for v in r])
print('TOTAL', len(rows), 'pickings')
cr.rollback()
