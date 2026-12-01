-- Five quants written on 2026-11-09/11 without a company, in locations of company 1 (stock card ignores them).
-- psql variables: target = uat | prod (checked against the cluster id), apply = 1 commits, otherwise rolls back.
-- Only company_id is written: quantity, reservation and location stay.
-- Undo: UPDATE stock_quant SET company_id = NULL WHERE id IN (<ids printed by this run>);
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
CREATE TEMP TABLE want (id int, code text, loc text);
INSERT INTO want VALUES (85419, '404020022', 'RM02/Stock'), (85420, '408010021', 'RM02/Stock'),
  (85423, '509030002', 'RM02/Stock'), (85439, '504040003', 'RM01/Stock'), (85440, '511010014', 'RM01/Stock');
CREATE TEMP TABLE todo AS
SELECT q.id, w.code, w.loc, q.quantity, q.reserved_quantity, l.company_id new_company
  FROM want w
  JOIN stock_quant q ON q.id = w.id
  JOIN product_product p ON p.id = q.product_id AND p.default_code = w.code
  JOIN stock_location l ON l.id = q.location_id AND l.complete_name = w.loc AND l.company_id = 1
 WHERE q.company_id IS NULL;
\echo '== quants to fix'
SELECT * FROM todo ORDER BY id;
DO $$
DECLARE n int; expected int;
BEGIN
  -- every listed quant must still be the same row; those already fixed are skipped
  IF (SELECT count(*) FROM want w JOIN stock_quant q ON q.id = w.id JOIN product_product p ON p.id = q.product_id AND p.default_code = w.code
       JOIN stock_location l ON l.id = q.location_id AND l.complete_name = w.loc
      WHERE q.company_id IS NULL OR q.company_id = 1) <> 5 THEN
    RAISE EXCEPTION 'a listed quant changed or disappeared: check again';
  END IF;
  SELECT count(*) INTO expected FROM todo;
  UPDATE stock_quant q SET company_id = t.new_company, write_date = now() AT TIME ZONE 'UTC' FROM todo t WHERE t.id = q.id;
  GET DIAGNOSTICS n = ROW_COUNT;
  IF n <> expected THEN RAISE EXCEPTION 'expected % rows, updated %', expected, n; END IF;
  RAISE NOTICE 'updated % quants', n;
END $$;
\echo '== quants of storable products still without company in internal/transit locations (expect 0)'
SELECT count(*) FROM stock_quant q JOIN stock_location l ON l.id = q.location_id AND l.usage IN ('internal', 'transit')
  JOIN product_product p ON p.id = q.product_id JOIN product_template t ON t.id = p.product_tmpl_id AND t.detailed_type = 'product'
 WHERE q.company_id IS NULL;
\if :apply
  COMMIT;
  \echo 'COMMITTED'
\else
  ROLLBACK;
  \echo 'ROLLED BACK (dry run, nothing saved)'
\endif
