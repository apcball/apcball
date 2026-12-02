-- FCA0083100 @ FG30/RT-BTV-อุดรธานี: move line 135203 stayed 'done' on the cancelled move 145391.
-- Reports count the line state, reset.sql counted the move state, so its adjustment (move 390000) double-corrected
-- and the location showed -1 before the cut-off. Set the line to 'cancel' to match its move.
-- No quant, no valuation. The row is dated inside the locked period: the lock is opened for this transaction only.
-- psql variables: target = uat | prod, apply = 1 commits, otherwise rolls back.
-- Undo (same bypass): UPDATE stock_move_line SET state = 'done' WHERE id = 135203;
\set ON_ERROR_STOP 1
BEGIN;
SET LOCAL lock_timeout = '10s';
SELECT set_config('precut.target', :'target', true) AS target;
DO $$ BEGIN
  IF (SELECT system_identifier FROM pg_control_system()) IS DISTINCT FROM (CASE current_setting('precut.target')
        WHEN 'uat' THEN 7648189425599078439 WHEN 'prod' THEN 7576184105925921775 END) THEN
    RAISE EXCEPTION 'connected cluster is not the "%" cluster: refusing to run', current_setting('precut.target');
  END IF;
END $$;
-- balance before the cut-off at this product/location, counted the way the reports count it
CREATE FUNCTION pg_temp.pre_sum() RETURNS numeric LANGUAGE sql AS $f$
  SELECT coalesce(sum(CASE WHEN l.location_dest_id = s.id THEN l.quantity_product_uom ELSE -l.quantity_product_uom END), 0)
    FROM stock_move_line l JOIN product_product p ON p.id = l.product_id
    JOIN stock_location s ON s.complete_name = 'FG30/RT-BTV-อุดรธานี' AND s.id IN (l.location_id, l.location_dest_id)
   WHERE p.default_code = 'FCA0083100' AND l.state = 'done' AND l.date < '2026-03-30 17:00'
$f$;
CREATE TEMP TABLE q0 AS
SELECT md5(string_agg(to_jsonb(q)::text, '' ORDER BY q.id)) h FROM stock_quant q
 WHERE q.product_id IN (SELECT id FROM product_product WHERE default_code = 'FCA0083100');
\echo '== before: balance before cut-off (expect -1)'
SELECT pg_temp.pre_sum();
SET LOCAL buz.valuation_lock_bypass = 'on';
DO $$
DECLARE n int;
BEGIN
  IF pg_temp.pre_sum() <> -1 THEN RAISE EXCEPTION 'balance before cut-off is %, expected -1 (already fixed or data changed)', pg_temp.pre_sum(); END IF;
  IF to_regclass('precutoff_reset_after') IS NOT NULL THEN
    EXECUTE 'SELECT count(*) FROM precutoff_reset_after WHERE tbl = ''stock_move_line'' AND id = 135203' INTO n;
    IF n <> 0 THEN RAISE EXCEPTION 'line 135203 is tracked by the reset rollback: stop'; END IF;
  END IF;
  UPDATE stock_move_line l SET state = 'cancel', write_date = now() AT TIME ZONE 'UTC'
    FROM stock_move m, product_product p
   WHERE l.id = 135203 AND m.id = l.move_id AND m.id = 145391 AND p.id = l.product_id AND p.default_code = 'FCA0083100'
     AND l.state = 'done' AND m.state = 'cancel' AND l.quantity = 1 AND l.date < '2026-03-30 17:00';
  GET DIAGNOSTICS n = ROW_COUNT;
  IF n <> 1 THEN RAISE EXCEPTION 'expected 1 line, updated %', n; END IF;
  IF pg_temp.pre_sum() <> 0 THEN RAISE EXCEPTION 'balance before cut-off is still %', pg_temp.pre_sum(); END IF;
  IF (SELECT md5(string_agg(to_jsonb(q)::text, '' ORDER BY q.id)) FROM stock_quant q
       WHERE q.product_id IN (SELECT id FROM product_product WHERE default_code = 'FCA0083100')) IS DISTINCT FROM (SELECT h FROM q0) THEN
    RAISE EXCEPTION 'quant changed';
  END IF;
  RAISE NOTICE 'ok: 1 line set to cancel, balance before cut-off 0, quants unchanged';
END $$;
\echo '== whole database: product x internal/transit location not 0 before cut-off, report basis (expect 0)'
SELECT count(*) FROM (
  SELECT x.pid, x.loc FROM (
    SELECT product_id pid, location_dest_id loc, quantity_product_uom q FROM stock_move_line WHERE state = 'done' AND date < '2026-03-30 17:00'
    UNION ALL SELECT product_id, location_id, -quantity_product_uom FROM stock_move_line WHERE state = 'done' AND date < '2026-03-30 17:00') x
  JOIN stock_location s ON s.id = x.loc AND s.usage IN ('internal', 'transit')
  JOIN product_product p ON p.id = x.pid JOIN product_template t ON t.id = p.product_tmpl_id AND t.detailed_type = 'product'
  GROUP BY 1, 2 HAVING abs(sum(x.q)) >= 0.00005) z;
\if :apply
  COMMIT;
  \echo 'COMMITTED'
\else
  ROLLBACK;
  \echo 'ROLLED BACK (dry run, nothing saved)'
\endif
