-- 201090319 ราวลอย B แบบบ้าน 172 Royal Oak L (2026-12-11, user approved option B)
-- product 12348 / tmpl 12387 was switched to service on 2026-05-26 while it still had
-- 20 units at RM02 with FIFO layers (157210-157215, 12,550.08); a duplicate storable
-- 15767 / tmpl 15901 was created. This script:
--   1. turns tmpl 12387 back into a storable FG product (categ 3272, PCS)
--   2. recreates its RM02/Stock quant = 20 (matches the open FIFO layers)
--   3. closes the pre-cut-off FG20 balance (+20 from RM02TOFG20, 30/11/2025) with a
--      qty-only adjustment just before the cut-off (FG20 never had valuation layers)
--   4. moves pricelist items 27821/27822 from 15767 to 12348, archives 15767 / 15901
-- psql -v apply=1 commits, anything else rolls back.
\set ON_ERROR_STOP 1
\pset pager off
BEGIN;
SET LOCAL lock_timeout = '20s';
SET LOCAL buz.valuation_lock_bypass = 'on';

DO $$ BEGIN
  IF (SELECT system_identifier FROM pg_control_system()) <> 7576184105925921775 THEN
    RAISE EXCEPTION 'not the production cluster';
  END IF;
  IF (SELECT detailed_type FROM product_template WHERE id = 12387) <> 'service' THEN
    RAISE EXCEPTION 'tmpl 12387 is no longer a service: already fixed?';
  END IF;
  IF EXISTS (SELECT 1 FROM stock_quant WHERE product_id IN (12348, 15767)) THEN
    RAISE EXCEPTION 'quants exist for 12348/15767';
  END IF;
  IF (SELECT sum(remaining_qty) FROM stock_valuation_layer WHERE product_id = 12348 AND warehouse_id = 14) <> 20 THEN
    RAISE EXCEPTION 'RM02 open layers are not 20';
  END IF;
  IF EXISTS (SELECT 1 FROM stock_move WHERE product_id = 15767 AND state <> 'cancel') THEN
    RAISE EXCEPTION '15767 has non-cancelled moves';
  END IF;
END $$;

-- 1. storable again
UPDATE product_template SET type = 'product', detailed_type = 'product', categ_id = 3272,
       uom_id = 27, uom_po_id = 27, sale_ok = true, invoice_policy = 'delivery',
       write_date = now() AT TIME ZONE 'UTC', write_uid = 2
 WHERE id = 12387;

-- 2. RM02 quant
INSERT INTO stock_quant (product_id, company_id, location_id, quantity, reserved_quantity, in_date,
                         create_date, write_date, create_uid, write_uid)
VALUES (12348, 1, 116, 20, 0, timestamp '2026-03-31 00:55:10',
        now() AT TIME ZONE 'UTC', now() AT TIME ZONE 'UTC', 2, 2);

-- 3. FG20 pre-cut-off close: FG20/Stock (60) -> Inventory adjustment (14), 20, no quant, no SVL
CREATE TEMP TABLE fx ON COMMIT DROP AS
SELECT nextval('stock_move_id_seq') mid, nextval('stock_move_line_id_seq') lid,
       timestamp '2026-03-30 16:59:59.999999' at, 'PRECUTOFF-RESET-20261211'::text ref;

INSERT INTO stock_move
SELECT (jsonb_populate_record(t, jsonb_build_object(
          'id', fx.mid, 'product_id', 12348, 'product_uom', 27, 'warehouse_id', 7,
          'location_id', 60, 'location_dest_id', 14,
          'name', fx.ref || ' 201090319', 'reference', fx.ref, 'backdate_remark', fx.ref,
          'product_qty', 20, 'product_uom_qty', 20, 'quantity', 20, 'weight', 0,
          'date', fx.at, 'create_date', now() AT TIME ZONE 'UTC', 'write_date', now() AT TIME ZONE 'UTC'))).*
  FROM stock_move t CROSS JOIN fx WHERE t.id = 141826;
INSERT INTO stock_move_line
SELECT (jsonb_populate_record(t, jsonb_build_object(
          'id', fx.lid, 'move_id', fx.mid, 'product_id', 12348, 'product_uom_id', 27,
          'product_category_name', (SELECT complete_name FROM product_category WHERE id = 3272),
          'location_id', 60, 'location_dest_id', 14, 'reference', fx.ref,
          'quantity', 20, 'quantity_product_uom', 20,
          'date', fx.at, 'create_date', now() AT TIME ZONE 'UTC', 'write_date', now() AT TIME ZONE 'UTC'))).*
  FROM stock_move_line t CROSS JOIN fx WHERE t.id = 131638;
SELECT 'new move', mid, 'new line', lid FROM fx;

-- 4. pricelist + archive duplicate
UPDATE product_pricelist_item SET product_id = 12348, write_date = now() AT TIME ZONE 'UTC'
 WHERE id IN (27821, 27822) AND product_id = 15767;
UPDATE product_product SET active = false, write_date = now() AT TIME ZONE 'UTC' WHERE id = 15767;
UPDATE product_template SET active = false, write_date = now() AT TIME ZONE 'UTC' WHERE id = 15901;

-- checks
\echo == done move-line balance per internal location (expect RM02 20, FG20 0)
WITH x AS (SELECT location_dest_id loc, quantity_product_uom q FROM stock_move_line WHERE product_id = 12348 AND state = 'done'
           UNION ALL SELECT location_id, -quantity_product_uom FROM stock_move_line WHERE product_id = 12348 AND state = 'done')
SELECT l.complete_name, sum(q) FROM x JOIN stock_location l ON l.id = x.loc WHERE l.usage = 'internal' GROUP BY 1;
\echo == quant / SVL
SELECT location_id, quantity FROM stock_quant WHERE product_id = 12348;
SELECT warehouse_id, sum(quantity), sum(value), sum(remaining_qty), sum(remaining_value) FROM stock_valuation_layer WHERE product_id = 12348 GROUP BY 1;
SELECT id, type, detailed_type, categ_id, uom_id, active FROM product_template WHERE id IN (12387, 15901);

DO $$ BEGIN
  IF (WITH x AS (SELECT location_dest_id loc, quantity_product_uom q FROM stock_move_line WHERE product_id = 12348 AND state = 'done'
                 UNION ALL SELECT location_id, -quantity_product_uom FROM stock_move_line WHERE product_id = 12348 AND state = 'done')
      SELECT coalesce(sum(q), 0) FROM x WHERE loc = 60) <> 0 THEN
    RAISE EXCEPTION 'FG20 balance not 0';
  END IF;
END $$;

\if :apply
  COMMIT;
  \echo COMMITTED
\else
  ROLLBACK;
  \echo ROLLED BACK (dry)
\endif
