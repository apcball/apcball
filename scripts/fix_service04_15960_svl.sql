-- SERVICE04 ค่าบริการ ขนส่งสินค้า1 (product 15960, consu, archived) - 2026-12-11, user approved
-- FG10 layers 213992 (DP-260610412) and 218027 (SO-26061828) left remaining -1 each at value 0.
-- Counter layers +1 @0 one second after each, originals' remaining set to 0. psql -v apply=1 commits.
\set ON_ERROR_STOP 1
\pset pager off
BEGIN;
SET LOCAL lock_timeout = '20s';

DO $$ BEGIN
  IF (SELECT system_identifier FROM pg_control_system()) <> 7576184105925921775 THEN
    RAISE EXCEPTION 'not the production cluster';
  END IF;
  IF (SELECT count(*) FROM stock_valuation_layer WHERE id IN (213992, 218027) AND product_id = 15960
        AND remaining_qty = -1 AND value = 0) <> 2 THEN
    RAISE EXCEPTION 'SVL state changed since the check: stop';
  END IF;
END $$;

INSERT INTO stock_valuation_layer (company_id, product_id, categ_id, warehouse_id, quantity, unit_cost, value,
    remaining_qty, remaining_value, description, accounting_date, create_date, write_date, create_uid, write_uid)
SELECT s.company_id, s.product_id, s.categ_id, s.warehouse_id, -s.quantity, 0, 0, 0, 0,
       'SERVICE-SVL-FIX-20261211 หักล้าง SVL ' || s.id || ' (สินค้า consu/service ไม่ควรมีสต็อก)',
       s.accounting_date + interval '1 second', s.create_date + interval '1 second',
       now() AT TIME ZONE 'UTC', 2, 2
  FROM stock_valuation_layer s WHERE s.id IN (213992, 218027);

UPDATE stock_valuation_layer SET remaining_qty = 0, remaining_value = 0, write_date = now() AT TIME ZONE 'UTC'
 WHERE id IN (213992, 218027);

\echo == after
SELECT id, warehouse_id, accounting_date, quantity, value, remaining_qty, remaining_value, left(description, 50)
  FROM stock_valuation_layer WHERE product_id = 15960 ORDER BY id;
SELECT warehouse_id, sum(quantity), sum(value), sum(remaining_qty) FROM stock_valuation_layer WHERE product_id = 15960 GROUP BY 1;

\if :apply
  COMMIT;
  \echo COMMITTED
\else
  ROLLBACK;
  \echo ROLLED BACK (dry)
\endif
