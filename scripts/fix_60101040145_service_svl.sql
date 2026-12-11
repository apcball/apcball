-- 60101040145 ค่าจ้างเชื่อมโครงเหล็ก 32x350x250 ข้าง R (product 12599, service) - 2026-12-11, user option 1
-- MO 1593 (MOW260600024) booked a finished line for this service product: SVL 207358 RM02 +17 @0,
-- unbuild 338 (UB/2606036) took it back from PD01: SVL 208358 PD01 -17 @0.
-- Counter layers (value 0) one second after each original, and the originals' remaining set to 0,
-- so the FIFO report has nothing left for this service product. psql -v apply=1 commits.
\set ON_ERROR_STOP 1
\pset pager off
BEGIN;
SET LOCAL lock_timeout = '20s';

DO $$ BEGIN
  IF (SELECT system_identifier FROM pg_control_system()) <> 7576184105925921775 THEN
    RAISE EXCEPTION 'not the production cluster';
  END IF;
  IF (SELECT count(*) FROM stock_valuation_layer WHERE product_id = 12599) <> 2
     OR (SELECT remaining_qty FROM stock_valuation_layer WHERE id = 207358) <> 17
     OR (SELECT remaining_qty FROM stock_valuation_layer WHERE id = 208358) <> -17 THEN
    RAISE EXCEPTION 'SVL state changed since the check: stop';
  END IF;
END $$;

INSERT INTO stock_valuation_layer (company_id, product_id, categ_id, warehouse_id, quantity, unit_cost, value,
    remaining_qty, remaining_value, description, accounting_date, create_date, write_date, create_uid, write_uid)
SELECT s.company_id, s.product_id, s.categ_id, s.warehouse_id, -s.quantity, 0, 0, 0, 0,
       'SERVICE-SVL-FIX-20261211 หักล้าง SVL ' || s.id || ' (สินค้า service ไม่ควรมีสต็อก)',
       s.accounting_date + interval '1 second', s.create_date + interval '1 second',
       now() AT TIME ZONE 'UTC', 2, 2
  FROM stock_valuation_layer s WHERE s.id IN (207358, 208358);

UPDATE stock_valuation_layer SET remaining_qty = 0, remaining_value = 0, write_date = now() AT TIME ZONE 'UTC'
 WHERE id IN (207358, 208358);

\echo == after
SELECT id, warehouse_id, accounting_date, quantity, value, remaining_qty, remaining_value, left(description, 50)
  FROM stock_valuation_layer WHERE product_id = 12599 ORDER BY id;
SELECT warehouse_id, sum(quantity), sum(value), sum(remaining_qty) FROM stock_valuation_layer WHERE product_id = 12599 GROUP BY 1;

\if :apply
  COMMIT;
  \echo COMMITTED
\else
  ROLLBACK;
  \echo ROLLED BACK (dry)
\endif
