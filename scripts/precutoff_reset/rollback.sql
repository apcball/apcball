-- Undo reset.sql: remove added rows, restore re-timed / re-tagged / queue columns from the audit table.
-- Refuses when any touched or added row differs from its state right after the apply (queue consumed,
-- document edited). Once a valuation lock date is set it also needs bypass = 1 (run.sh: BYPASS_LOCK=1),
-- which opens the lock for this transaction only.
\set ON_ERROR_STOP 1
BEGIN;
SELECT set_config('precut.target', :'target', true) AS target;
\if :bypass
  SET LOCAL buz.valuation_lock_bypass = 'on';
\endif
DO $$ BEGIN
  IF (SELECT system_identifier FROM pg_control_system()) IS DISTINCT FROM (CASE current_setting('precut.target')
        WHEN 'uat' THEN 7648189425599078439 WHEN 'prod' THEN 7576184105925921775 END) THEN
    RAISE EXCEPTION 'connected cluster is not the "%" cluster: refusing to run', current_setting('precut.target');
  END IF;
  IF EXISTS (
    SELECT 1 FROM precutoff_reset_after a
      LEFT JOIN stock_valuation_layer l ON a.tbl = 'stock_valuation_layer' AND l.id = a.id
      LEFT JOIN stock_move m ON a.tbl = 'stock_move' AND m.id = a.id
      LEFT JOIN stock_move_line s ON a.tbl = 'stock_move_line' AND s.id = a.id
      LEFT JOIN stock_picking p ON a.tbl = 'stock_picking' AND p.id = a.id
     WHERE a.data IS DISTINCT FROM CASE a.tbl
       WHEN 'stock_valuation_layer' THEN jsonb_build_array(l.accounting_date, l.create_date, l.quantity, l.value, l.remaining_qty, l.remaining_value)
       WHEN 'stock_move' THEN jsonb_build_array(m.date, m.reference, m.state, m.product_qty, m.product_uom_qty, m.quantity)
       WHEN 'stock_move_line' THEN jsonb_build_array(s.date, s.reference, s.quantity, s.state)
       ELSE jsonb_build_array(p.date_done) END) THEN
    RAISE EXCEPTION 'rows changed since the apply: restoring would overwrite later work (queue could come back as ghost stock). Stop.';
  END IF;
END $$;
DELETE FROM stock_valuation_layer WHERE id IN (SELECT id FROM precutoff_reset_insert WHERE tbl = 'stock_valuation_layer');
DELETE FROM stock_move_line WHERE id IN (SELECT id FROM precutoff_reset_insert WHERE tbl = 'stock_move_line');
DELETE FROM stock_move WHERE id IN (SELECT id FROM precutoff_reset_insert WHERE tbl = 'stock_move');
UPDATE stock_valuation_layer x SET
  accounting_date = r.accounting_date, create_date = r.create_date, remaining_qty = r.remaining_qty, remaining_value = r.remaining_value
  FROM precutoff_reset_audit a, LATERAL jsonb_populate_record(NULL::stock_valuation_layer, a.data) r
 WHERE a.tbl = 'stock_valuation_layer' AND a.id = x.id;
UPDATE stock_move x SET date = r.date, reference = r.reference, backdate_remark = r.backdate_remark,
  product_qty = r.product_qty, product_uom_qty = r.product_uom_qty, quantity = r.quantity
  FROM precutoff_reset_audit a, LATERAL jsonb_populate_record(NULL::stock_move, a.data) r
 WHERE a.tbl = 'stock_move' AND a.id = x.id;
UPDATE stock_move_line x SET date = r.date, reference = r.reference, state = r.state
  FROM precutoff_reset_audit a, LATERAL jsonb_populate_record(NULL::stock_move_line, a.data) r
 WHERE a.tbl = 'stock_move_line' AND a.id = x.id;
UPDATE stock_picking x SET date_done = r.date_done
  FROM precutoff_reset_audit a, LATERAL jsonb_populate_record(NULL::stock_picking, a.data) r
 WHERE a.tbl = 'stock_picking' AND a.id = x.id;
SELECT tbl, count(*) restored FROM precutoff_reset_audit GROUP BY 1 ORDER BY 1;
DROP TABLE precutoff_reset_audit, precutoff_reset_insert, precutoff_reset_after;
COMMIT;
