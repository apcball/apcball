-- Pre-cutoff reset: everything before each product/warehouse's MOGEN_OB opening becomes 0.
-- Run through run.sh only. psql variables: target = uat | prod (checked against the cluster id),
-- apply = 1 commits, otherwise rolls back; zero_head = 1 also runs the optional step 6.
-- Set the valuation lock (lock.sh, 31/03/2026) right after a committed run.
--
-- Periods (UTC):  A = before cut-off 2026-03-30 17:00 (31/03 00:00 Thai)
--                 B = not an opening entry, from the cut-off up to the pair's first opening entry
--                 C = everything else from the cut-off on
-- Quant is the truth and is never written. Opening documents are never edited.
--   1. B entries are re-timed to old + 8h01m (after the opening, same Thai day, same order).
--   2. A is cancelled by an adjustment just before the cut-off.
--   3. W is added after the opening, the first of 0, A, -B, A-B that makes C+B+W equal the quant
--      (SVL per warehouse, move lines per location). None fits: W = 0, reported as an exception.
--      Decided by hand (user, 01/12): 401020002 PD01 carries its pre-cut-off balance after the opening
--      (choice A) although the test fits no option (UoM rounding; stays on the count list).
--   4. IMEX-REBASELINE tags are removed (those entries become plain ones, after the opening).
--   5. Open FIFO queue before the cut-off is cleared (MT00811210 FG10 moves to layer 112070).
--   6. (optional) Done moves before the cut-off that have no move line (done = 0, header quantity left) get a zero header:
--      imex counts the header of such a move.
\set ON_ERROR_STOP 1
\pset pager off
BEGIN ISOLATION LEVEL REPEATABLE READ;
SET LOCAL lock_timeout = '20s';
SELECT set_config('precut.target', :'target', true) AS target;

DO $$ BEGIN
  IF (SELECT system_identifier FROM pg_control_system()) IS DISTINCT FROM (CASE current_setting('precut.target')
        WHEN 'uat' THEN 7648189425599078439 WHEN 'prod' THEN 7576184105925921775 END) THEN
    RAISE EXCEPTION 'connected cluster is not the "%" cluster: refusing to run', current_setting('precut.target');
  END IF;
  IF to_regclass('precutoff_reset_audit') IS NOT NULL THEN
    RAISE EXCEPTION 'already applied (precutoff_reset_audit exists): rollback first';
  END IF;
  IF (SELECT count(*) FROM stock_move WHERE id = 141826) <> 1
     OR (SELECT count(*) FROM stock_move_line WHERE id = 131638) <> 1 THEN
    RAISE EXCEPTION 'template move or line missing';
  END IF;
  IF EXISTS (SELECT 1 FROM ir_config_parameter WHERE key = 'buz_valuation_lock.lock_date' AND btrim(value) <> '') THEN
    RAISE EXCEPTION 'a valuation lock date is set';
  END IF;
END $$;

-- constants
CREATE TEMP TABLE k AS SELECT
  timestamp '2026-03-30 17:00:00'        AS cut,
  timestamp '2026-03-30 16:59:59.999999' AS pre_at,
  timestamp '2026-03-31 00:56:00'        AS ob_end,
  timestamp '2026-03-31 00:00:00'        AS no_ob_at,
  timestamp '2026-03-31 09:00:00'        AS after_at,
  interval '8 hours 1 minute'            AS shift,
  14                                     AS inv_loc,
  'PRECUTOFF-RESET-20261201'::text       AS ref,
  (:zero_head = 1)                       AS zh;

CREATE TABLE precutoff_reset_audit (tbl text, id int, data jsonb, PRIMARY KEY (tbl, id));
CREATE TABLE precutoff_reset_insert (tbl text, id int, PRIMARY KEY (tbl, id));

CREATE TEMP TABLE prod AS
SELECT p.id pid, p.default_code code, t.uom_id uom, t.categ_id, c.complete_name categ, coalesce(p.weight, 0) weight
  FROM product_product p JOIN product_template t ON t.id = p.product_tmpl_id AND t.detailed_type = 'product'
  JOIN product_category c ON c.id = t.categ_id;
CREATE INDEX ON prod (pid);

CREATE TEMP TABLE loc AS
SELECT id, warehouse_id wid, complete_name, company_id FROM stock_location WHERE usage IN ('internal', 'transit');
CREATE INDEX ON loc (id);

CREATE TEMP TABLE ob_move AS
SELECT m.id FROM stock_move m JOIN stock_picking sp ON sp.id = m.picking_id JOIN res_partner r ON r.id = sp.partner_id
 WHERE r.name ILIKE 'MOG%OB' AND m.state = 'done';
CREATE INDEX ON ob_move (id);

CREATE TEMP TABLE tag_move AS
SELECT id FROM stock_move WHERE reference LIKE 'IMEX-REBASELINE%';

CREATE TEMP TABLE quant_loc AS
SELECT q.product_id pid, q.location_id loc, sum(q.quantity) q FROM stock_quant q
 WHERE q.location_id IN (SELECT id FROM loc) GROUP BY 1, 2;
CREATE INDEX ON quant_loc (pid, loc);
CREATE TEMP TABLE quant_md5 AS
SELECT md5(string_agg(id || ':' || quantity || ':' || reserved_quantity || ':' || location_id, ',' ORDER BY id)) h FROM stock_quant;

-- imex "Initial" per location: quant - moves since the cut-off (move header when a done move has no line)
CREATE OR REPLACE FUNCTION pg_temp.imex_initial() RETURNS TABLE (pid int, loc int, init numeric)
LANGUAGE sql AS $f$
  WITH cand AS (
    SELECT m.id, m.product_id, m.location_id, m.location_dest_id, m.product_qty,
           EXISTS (SELECT 1 FROM stock_move_line l WHERE l.move_id = m.id AND l.quantity <> 0) has_line
      FROM stock_move m, k WHERE m.state = 'done' AND m.date >= k.cut AND m.product_id IN (SELECT pid FROM prod)),
  leg AS (
    SELECT l.product_id pid, l.location_id src, l.location_dest_id dst, l.quantity_product_uom q
      FROM stock_move_line l JOIN cand c ON c.id = l.move_id AND c.has_line AND l.state = 'done'
    UNION ALL
    SELECT product_id, location_id, location_dest_id, product_qty::numeric FROM cand WHERE NOT has_line),
  flow AS (SELECT pid, dst loc, q FROM leg UNION ALL SELECT pid, src, -q FROM leg),
  net AS (SELECT flow.pid, flow.loc, sum(q) q FROM flow JOIN loc ON loc.id = flow.loc GROUP BY 1, 2)
  SELECT coalesce(n.pid, t.pid), coalesce(n.loc, t.loc), coalesce(t.q, 0) - coalesce(n.q, 0)
    FROM net n FULL JOIN quant_loc t ON t.pid = n.pid AND t.loc = n.loc
$f$;
CREATE TEMP TABLE imex0 AS SELECT * FROM pg_temp.imex_initial() WHERE false;
-- "before" imex: taken before any row is touched
INSERT INTO imex0 SELECT * FROM pg_temp.imex_initial();

-- tagged moves that have no move line get one (imex already reads the header quantity)
CREATE TEMP TABLE tag_noline AS
SELECT nextval(pg_get_serial_sequence('stock_move_line', 'id'))::int lid, m.*
  FROM stock_move m
 WHERE m.id IN (SELECT id FROM tag_move) AND m.state = 'done' AND m.product_qty <> 0
   AND NOT EXISTS (SELECT 1 FROM stock_move_line l WHERE l.move_id = m.id AND l.quantity <> 0);
INSERT INTO stock_move_line
SELECT (jsonb_populate_record(t, jsonb_build_object(
          'id', n.lid, 'move_id', n.id, 'company_id', n.company_id, 'product_id', n.product_id,
          'product_uom_id', n.product_uom, 'location_id', n.location_id, 'location_dest_id', n.location_dest_id,
          'reference', n.reference, 'quantity', n.product_qty, 'quantity_product_uom', n.product_qty,
          'date', n.date, 'create_date', now() AT TIME ZONE 'UTC', 'write_date', now() AT TIME ZONE 'UTC',
          'product_category_name', p.categ))).*
  FROM stock_move_line t CROSS JOIN tag_noline n JOIN prod p ON p.pid = n.product_id
 WHERE t.id = 131638;
INSERT INTO precutoff_reset_insert SELECT 'stock_move_line', lid FROM tag_noline;

-- lines of tagged moves left in state 'cancel' on a done move are invisible to imex and the stock card:
-- they become real lines (the plain correction after the opening)
INSERT INTO precutoff_reset_audit
SELECT 'stock_move_line', l.id, to_jsonb(l) FROM stock_move_line l JOIN stock_move m ON m.id = l.move_id
 WHERE m.id IN (SELECT id FROM tag_move) AND m.state = 'done' AND l.state IS DISTINCT FROM 'done';
UPDATE stock_move_line SET state = 'done', write_date = now() AT TIME ZONE 'UTC'
 WHERE id IN (SELECT id FROM precutoff_reset_audit WHERE tbl = 'stock_move_line');
\echo '== tagged move lines set from cancel to done'
SELECT count(*) FROM precutoff_reset_audit WHERE tbl = 'stock_move_line';

-- first opening entry per product/warehouse
CREATE TEMP TABLE fo AS
SELECT l.product_id pid, l.warehouse_id wid, min(coalesce(l.accounting_date, l.create_date)) at
  FROM stock_valuation_layer l, k
 WHERE l.stock_move_id IN (SELECT id FROM ob_move)
   AND coalesce(l.accounting_date, l.create_date) >= k.cut AND coalesce(l.accounting_date, l.create_date) < k.ob_end
 GROUP BY 1, 2;
CREATE INDEX ON fo (pid, wid);

CREATE TEMP TABLE sv AS
SELECT l.id, l.product_id pid, l.warehouse_id wid, l.stock_move_id mid, l.quantity q, l.value v,
       coalesce(l.accounting_date, l.create_date) d,
       CASE WHEN coalesce(l.accounting_date, l.create_date) < k.cut THEN 'A'
            WHEN (l.stock_move_id IS NULL OR l.stock_move_id NOT IN (SELECT id FROM ob_move))
                 AND coalesce(l.accounting_date, l.create_date) <= coalesce(fo.at, k.no_ob_at) THEN 'B'
            ELSE 'C' END per,
       coalesce(l.stock_move_id IN (SELECT id FROM tag_move), false) tag
  FROM stock_valuation_layer l CROSS JOIN k
  JOIN prod p ON p.pid = l.product_id
  LEFT JOIN fo ON fo.pid = l.product_id AND fo.wid = l.warehouse_id;
CREATE INDEX ON sv (pid, wid);

CREATE TEMP TABLE ml AS
SELECT x.lid, x.mid, x.pid, x.loc, x.q, x.d,
       CASE WHEN x.d < k.cut THEN 'A'
            WHEN x.mid NOT IN (SELECT id FROM ob_move) AND x.d <= coalesce(fo.at, k.no_ob_at) THEN 'B'
            ELSE 'C' END per
  FROM (SELECT s.id lid, s.move_id mid, s.product_id pid, s.location_dest_id loc, s.quantity_product_uom q, s.date d
          FROM stock_move_line s JOIN stock_move m ON m.id = s.move_id AND m.state = 'done' AND s.state = 'done'
        UNION ALL
        SELECT s.id, s.move_id, s.product_id, s.location_id, -s.quantity_product_uom, s.date
          FROM stock_move_line s JOIN stock_move m ON m.id = s.move_id AND m.state = 'done' AND s.state = 'done') x
  CROSS JOIN k JOIN loc ON loc.id = x.loc JOIN prod p ON p.pid = x.pid
  LEFT JOIN fo ON fo.pid = x.pid AND fo.wid = loc.wid;
CREATE INDEX ON ml (pid, loc);

-- ---------------- SVL per product/warehouse ----------------
CREATE TEMP TABLE pair AS
WITH s AS (
  SELECT pid, wid,
    coalesce(sum(q) FILTER (WHERE per = 'A'), 0) aq, coalesce(sum(v) FILTER (WHERE per = 'A'), 0) av,
    coalesce(sum(q) FILTER (WHERE per = 'B'), 0) bq, coalesce(sum(v) FILTER (WHERE per = 'B'), 0) bv,
    coalesce(sum(q) FILTER (WHERE per = 'C'), 0) cq, coalesce(sum(v) FILTER (WHERE per = 'C'), 0) cv,
    coalesce(sum(q) FILTER (WHERE NOT tag), 0) guard0, bool_or(tag) tagged, count(*) FILTER (WHERE per = 'B') nb
  FROM sv GROUP BY 1, 2),
qt AS (SELECT t.pid, loc.wid, sum(t.q) q FROM quant_loc t JOIN loc ON loc.id = t.loc GROUP BY 1, 2),
j AS (
  SELECT s.*, coalesce(qt.q, 0) quant,
         (abs(aq) >= 0.00005 OR abs(round(av, 2)) >= 0.01) fix_a
    FROM s LEFT JOIN qt USING (pid, wid))
SELECT j.*,
  CASE WHEN NOT (fix_a OR nb > 0) THEN NULL
       WHEN abs(cq + bq - quant) < 0.00005 THEN '0'
       WHEN fix_a AND abs(cq + bq + aq - quant) < 0.00005 THEN 'A'
       WHEN abs(cq - quant) < 0.00005 THEN '-B'
       WHEN fix_a AND abs(cq + aq - quant) < 0.00005 THEN 'A-B'
       ELSE 'none' END choice
  FROM j WHERE fix_a OR nb > 0;

-- decided by hand: carry A although no option equals the quant
DO $$
DECLARE n int;
BEGIN
  UPDATE pair x SET choice = 'A' FROM prod p, stock_warehouse w
   WHERE p.pid = x.pid AND w.id = x.wid AND p.code = '401020002' AND w.code = 'PD01' AND x.choice = 'none' AND x.fix_a;
  GET DIAGNOSTICS n = ROW_COUNT;
  IF n <> 1 THEN RAISE EXCEPTION 'hand decision 401020002 PD01: expected 1 pair with choice none, got % (data changed, decide again)', n; END IF;
END $$;

CREATE TEMP TABLE adj AS
SELECT nextval(pg_get_serial_sequence('stock_valuation_layer', 'id'))::int id, x.*
  FROM (
    SELECT pid, wid, 'pre' kind, -aq q, -av v FROM pair WHERE fix_a
    UNION ALL
    SELECT pid, wid, 'after',
           CASE choice WHEN 'A' THEN aq WHEN '-B' THEN -bq ELSE aq - bq END,
           CASE choice WHEN 'A' THEN av WHEN '-B' THEN -bv ELSE av - bv END
      FROM pair WHERE choice IN ('A', '-B', 'A-B')) x
 WHERE q <> 0 OR v <> 0;

-- ---------------- move lines per product/location ----------------
CREATE TEMP TABLE pl AS
WITH s AS (
  SELECT pid, loc,
    coalesce(sum(q) FILTER (WHERE per = 'A'), 0) aq, coalesce(sum(q) FILTER (WHERE per = 'B'), 0) bq,
    coalesce(sum(q) FILTER (WHERE per = 'C'), 0) cq, count(*) FILTER (WHERE per = 'B') nb
  FROM ml GROUP BY 1, 2),
j AS (SELECT s.*, coalesce(t.q, 0) quant, abs(aq) >= 0.00005 fix_a FROM s LEFT JOIN quant_loc t USING (pid, loc))
SELECT j.*,
  CASE WHEN abs(cq + bq - quant) < 0.00005 THEN '0'
       WHEN fix_a AND abs(cq + bq + aq - quant) < 0.00005 THEN 'A'
       WHEN abs(cq - quant) < 0.00005 THEN '-B'
       WHEN fix_a AND abs(cq + aq - quant) < 0.00005 THEN 'A-B'
       ELSE 'none' END choice
  FROM j WHERE fix_a OR nb > 0;

-- q > 0 means stock comes INTO the location in the move-line ledger
CREATE TEMP TABLE mv AS
SELECT nextval(pg_get_serial_sequence('stock_move', 'id'))::int mid,
       nextval(pg_get_serial_sequence('stock_move_line', 'id'))::int lid, x.*
  FROM (
    SELECT pid, loc, 'pre' kind, -aq q FROM pl WHERE fix_a
    UNION ALL
    SELECT pid, loc, 'after', CASE choice WHEN 'A' THEN aq WHEN '-B' THEN -bq ELSE aq - bq END
      FROM pl WHERE choice IN ('A', '-B', 'A-B')) x
 WHERE abs(q) >= 0.00005;

-- ---------------- audit of every row that will be updated ----------------
CREATE TEMP TABLE re_move AS
SELECT DISTINCT mid FROM (
  SELECT mid FROM sv WHERE per = 'B' AND mid IS NOT NULL
  UNION SELECT mid FROM ml WHERE per = 'B'
  UNION SELECT id FROM tag_move) x;
CREATE TEMP TABLE re_svl AS
SELECT id FROM sv WHERE per = 'B'
UNION SELECT s.id FROM sv s, k WHERE s.mid IN (SELECT mid FROM re_move) AND s.d >= k.cut AND s.d < k.ob_end
                                   AND s.mid NOT IN (SELECT id FROM ob_move);
CREATE TEMP TABLE queue AS
SELECT l.id, l.product_id pid, l.warehouse_id wid, l.remaining_qty rq, l.remaining_value rv
  FROM stock_valuation_layer l, k
 WHERE coalesce(l.accounting_date, l.create_date) < k.cut AND l.product_id IN (SELECT pid FROM prod)
   AND (abs(coalesce(l.remaining_qty, 0)) >= 0.00005 OR abs(coalesce(l.remaining_value, 0)) >= 0.01);

INSERT INTO precutoff_reset_audit
SELECT 'stock_valuation_layer', l.id, to_jsonb(l) FROM stock_valuation_layer l
 WHERE l.id IN (SELECT id FROM re_svl UNION SELECT id FROM queue UNION SELECT 112070);
INSERT INTO precutoff_reset_audit
SELECT 'stock_move', m.id, to_jsonb(m) FROM stock_move m WHERE m.id IN (SELECT mid FROM re_move);
INSERT INTO precutoff_reset_audit
SELECT 'stock_move_line', l.id, to_jsonb(l) FROM stock_move_line l
 WHERE l.move_id IN (SELECT mid FROM re_move) AND l.id NOT IN (SELECT id FROM precutoff_reset_insert WHERE tbl = 'stock_move_line')
ON CONFLICT DO NOTHING;
CREATE TEMP TABLE zero_head AS
SELECT m.id FROM stock_move m, k
 WHERE k.zh AND m.state = 'done' AND m.date < k.cut AND m.product_qty <> 0 AND m.product_id IN (SELECT pid FROM prod)
   AND NOT EXISTS (SELECT 1 FROM stock_move_line l WHERE l.move_id = m.id AND l.quantity <> 0);
INSERT INTO precutoff_reset_audit
SELECT 'stock_move', m.id, to_jsonb(m) FROM stock_move m WHERE m.id IN (SELECT id FROM zero_head)
ON CONFLICT DO NOTHING;
INSERT INTO precutoff_reset_audit
SELECT 'stock_picking', sp.id, to_jsonb(sp) FROM stock_picking sp, k
 WHERE sp.id IN (SELECT picking_id FROM stock_move WHERE id IN (SELECT mid FROM re_move) AND picking_id IS NOT NULL)
   AND sp.date_done >= k.cut AND sp.date_done < k.ob_end;

-- the re-time moves create_date, the FIFO queue key: no re-timed layer may hold open queue
DO $$ BEGIN
  IF EXISTS (SELECT 1 FROM stock_valuation_layer WHERE id IN (SELECT id FROM re_svl)
              AND (coalesce(remaining_qty, 0) <> 0 OR coalesce(remaining_value, 0) <> 0)) THEN
    RAISE EXCEPTION 'a layer to be re-timed holds open queue: %', (SELECT string_agg(id::text, ',') FROM stock_valuation_layer
      WHERE id IN (SELECT id FROM re_svl) AND (coalesce(remaining_qty, 0) <> 0 OR coalesce(remaining_value, 0) <> 0));
  END IF;
END $$;

-- 1. re-time
UPDATE stock_valuation_layer l SET
  accounting_date = CASE WHEN l.accounting_date >= k.cut AND l.accounting_date < k.ob_end THEN l.accounting_date + k.shift ELSE l.accounting_date END,
  create_date = CASE WHEN l.create_date >= k.cut AND l.create_date < k.ob_end THEN l.create_date + k.shift ELSE l.create_date END,
  write_date = now() AT TIME ZONE 'UTC'
 FROM k WHERE l.id IN (SELECT id FROM re_svl);
UPDATE stock_move m SET date = m.date + k.shift, write_date = now() AT TIME ZONE 'UTC'
  FROM k WHERE m.id IN (SELECT mid FROM re_move) AND m.id NOT IN (SELECT id FROM tag_move)
   AND m.date >= k.cut AND m.date < k.ob_end;
UPDATE stock_move_line l SET date = l.date + k.shift, write_date = now() AT TIME ZONE 'UTC'
  FROM k WHERE l.move_id IN (SELECT mid FROM re_move) AND l.move_id NOT IN (SELECT id FROM tag_move)
   AND l.date >= k.cut AND l.date < k.ob_end;
UPDATE stock_picking sp SET date_done = sp.date_done + k.shift, write_date = now() AT TIME ZONE 'UTC'
  FROM k WHERE sp.id IN (SELECT id FROM precutoff_reset_audit WHERE tbl = 'stock_picking');

-- 4. tagged entries: plain entries after the opening
UPDATE stock_move m SET reference = 'PRECUTOFF-ADJ-20260331', date = k.no_ob_at + k.shift, write_date = now() AT TIME ZONE 'UTC'
  FROM k WHERE m.id IN (SELECT id FROM tag_move);
UPDATE stock_move_line l SET reference = 'PRECUTOFF-ADJ-20260331', date = k.no_ob_at + k.shift, write_date = now() AT TIME ZONE 'UTC'
  FROM k WHERE l.move_id IN (SELECT id FROM tag_move);

-- 2 + 3. valuation adjustments
INSERT INTO stock_valuation_layer (id, company_id, product_id, categ_id, warehouse_id, quantity, unit_cost, value,
    remaining_qty, remaining_value, description, accounting_date, create_date, write_date, create_uid, write_uid)
SELECT a.id, 1, a.pid, p.categ_id, a.wid, a.q, CASE WHEN a.q <> 0 THEN abs(a.v / a.q) ELSE 0 END, a.v, 0, 0,
       k.ref || CASE a.kind WHEN 'pre' THEN ' ล้างยอดก่อน 31/03/2026' ELSE ' ปรับหลังยอดตั้งต้นให้ตรงสต็อก' END,
       CASE a.kind WHEN 'pre' THEN k.pre_at ELSE k.after_at END,
       CASE a.kind WHEN 'pre' THEN k.pre_at ELSE k.after_at END,
       now() AT TIME ZONE 'UTC', 2, 2
  FROM adj a JOIN prod p ON p.pid = a.pid CROSS JOIN k;
INSERT INTO precutoff_reset_insert SELECT 'stock_valuation_layer', id FROM adj;

-- 2 + 3. move-line adjustments (no quant, no valuation)
INSERT INTO stock_move
SELECT (jsonb_populate_record(t, jsonb_build_object(
          'id', mv.mid, 'product_id', mv.pid, 'product_uom', p.uom, 'warehouse_id', loc.wid,
          'location_id', CASE WHEN mv.q > 0 THEN k.inv_loc ELSE mv.loc END,
          'location_dest_id', CASE WHEN mv.q > 0 THEN mv.loc ELSE k.inv_loc END,
          'name', k.ref || ' ' || p.code, 'reference', k.ref, 'backdate_remark', k.ref,
          'product_qty', abs(mv.q), 'product_uom_qty', abs(mv.q), 'quantity', abs(mv.q), 'weight', p.weight * abs(mv.q),
          'date', CASE mv.kind WHEN 'pre' THEN k.pre_at ELSE k.after_at END,
          'create_date', now() AT TIME ZONE 'UTC', 'write_date', now() AT TIME ZONE 'UTC'))).*
  FROM stock_move t CROSS JOIN mv CROSS JOIN k JOIN prod p ON p.pid = mv.pid JOIN loc ON loc.id = mv.loc
 WHERE t.id = 141826;
INSERT INTO stock_move_line
SELECT (jsonb_populate_record(t, jsonb_build_object(
          'id', mv.lid, 'move_id', mv.mid, 'product_id', mv.pid, 'product_uom_id', p.uom, 'product_category_name', p.categ,
          'location_id', CASE WHEN mv.q > 0 THEN k.inv_loc ELSE mv.loc END,
          'location_dest_id', CASE WHEN mv.q > 0 THEN mv.loc ELSE k.inv_loc END,
          'reference', k.ref, 'quantity', abs(mv.q), 'quantity_product_uom', abs(mv.q),
          'date', CASE mv.kind WHEN 'pre' THEN k.pre_at ELSE k.after_at END,
          'create_date', now() AT TIME ZONE 'UTC', 'write_date', now() AT TIME ZONE 'UTC'))).*
  FROM stock_move_line t CROSS JOIN mv CROSS JOIN k JOIN prod p ON p.pid = mv.pid
 WHERE t.id = 131638;
INSERT INTO precutoff_reset_insert SELECT 'stock_move', mid FROM mv UNION ALL SELECT 'stock_move_line', lid FROM mv;

-- 5. queue
DO $$ BEGIN
  IF EXISTS (SELECT 1 FROM queue q JOIN prod p ON p.pid = q.pid WHERE p.code = 'MT00811210') THEN
    IF (SELECT coalesce(remaining_qty, 0) FROM stock_valuation_layer WHERE id = 112070) <> 0
       OR (SELECT quantity FROM stock_valuation_layer WHERE id = 112070) < (SELECT sum(rq) FROM queue q JOIN prod p ON p.pid = q.pid WHERE p.code = 'MT00811210') THEN
      RAISE EXCEPTION 'layer 112070 cannot take the MT00811210 queue';
    END IF;
    UPDATE stock_valuation_layer SET
        remaining_qty = (SELECT sum(rq) FROM queue q JOIN prod p ON p.pid = q.pid WHERE p.code = 'MT00811210'),
        remaining_value = (SELECT sum(rv) FROM queue q JOIN prod p ON p.pid = q.pid WHERE p.code = 'MT00811210'),
        write_date = now() AT TIME ZONE 'UTC'
     WHERE id = 112070;
  END IF;
END $$;
UPDATE stock_valuation_layer SET remaining_qty = 0, remaining_value = 0, write_date = now() AT TIME ZONE 'UTC'
 WHERE id IN (SELECT id FROM queue);

-- 6. zero the header of pre-cut-off done moves without a line
UPDATE stock_move SET product_qty = 0, product_uom_qty = 0, quantity = 0, backdate_remark = (SELECT ref FROM k) || ' zero header',
       write_date = now() AT TIME ZONE 'UTC'
 WHERE id IN (SELECT id FROM zero_head);
\echo '== documents whose header quantity is zeroed'
SELECT coalesce(sp.name, a.data->>'reference') doc, count(*) moves, sum((a.data->>'product_qty')::numeric) header_qty
  FROM zero_head z JOIN precutoff_reset_audit a ON a.tbl = 'stock_move' AND a.id = z.id
  LEFT JOIN stock_picking sp ON sp.id = (a.data->>'picking_id')::int GROUP BY 1 ORDER BY 2 DESC;

-- ================= checks =================
CREATE TEMP TABLE sv1 AS
SELECT l.id, l.product_id pid, l.warehouse_id wid, l.quantity q, l.value v, coalesce(l.accounting_date, l.create_date) d,
       l.remaining_qty rq, coalesce(l.stock_move_id IN (SELECT id FROM ob_move), false) ob,
       coalesce(m.reference, '') LIKE 'IMEX-REBASELINE%' tag
  FROM stock_valuation_layer l JOIN prod p ON p.pid = l.product_id LEFT JOIN stock_move m ON m.id = l.stock_move_id;
CREATE INDEX ON sv1 (pid, wid);

CREATE TEMP TABLE after_pair AS
SELECT s.pid, s.wid,
  coalesce(sum(q) FILTER (WHERE d < k.cut), 0) preq, coalesce(sum(v) FILTER (WHERE d < k.cut), 0) prev,
  coalesce(sum(q) FILTER (WHERE d >= k.cut AND NOT ob AND d <= coalesce(fo.at, k.no_ob_at)), 0) beforeq,
  coalesce(sum(v) FILTER (WHERE d >= k.cut AND NOT ob AND d <= coalesce(fo.at, k.no_ob_at)), 0) beforev,
  coalesce(sum(q) FILTER (WHERE d >= k.cut), 0) winq, coalesce(sum(v) FILTER (WHERE d >= k.cut), 0) winv,
  coalesce(sum(q) FILTER (WHERE NOT tag), 0) guard1,
  coalesce(sum(rq), 0) queueq
  FROM sv1 s CROSS JOIN k LEFT JOIN fo ON fo.pid = s.pid AND fo.wid = s.wid
 WHERE (s.pid, s.wid) IN (SELECT pid, wid FROM pair UNION SELECT pid, wid FROM queue)
 GROUP BY 1, 2;

CREATE TEMP TABLE imex1 AS SELECT * FROM pg_temp.imex_initial();

CREATE TEMP TABLE report_pair AS
SELECT w.code wh, p.code, x.choice, x.tagged, round(x.aq, 4) pre_q, round(x.av, 2) pre_v, round(x.bq, 4) before_ob_q, round(x.bv, 2) before_ob_v,
       round(x.cq, 4) after_q, x.quant,
       round(x.bq + x.cq, 4) window_q_old, round(a.winq, 4) window_q_new,
       round(x.bv + x.cv, 2) window_v_old, round(a.winv, 2) window_v_new,
       round(x.guard0, 4) guard_old, round(a.guard1, 4) guard_new
  FROM pair x JOIN after_pair a USING (pid, wid) JOIN prod p USING (pid) JOIN stock_warehouse w ON w.id = x.wid;

\echo
\echo '== SVL pairs by choice (0 = window unchanged)'
SELECT choice, tagged, count(*) pairs, count(*) FILTER (WHERE pre_q <> 0 OR abs(pre_v) >= 0.01) with_pre, count(*) FILTER (WHERE before_ob_q <> 0 OR before_ob_v <> 0) with_before_ob,
       sum(pre_q) pre_q, sum(pre_v) pre_v, sum(window_q_new - window_q_old) window_dq, sum(window_v_new - window_v_old) window_dv
  FROM report_pair GROUP BY 1, 2 ORDER BY 1, 2;
\echo '== move-line rows by choice'
SELECT choice, count(*) locations, count(*) FILTER (WHERE fix_a) with_pre, sum(aq) pre_q, count(*) FILTER (WHERE nb > 0) with_before_ob FROM pl GROUP BY 1 ORDER BY 1;
\echo '== rows written'
SELECT 'valuation layers added' what, count(*) n, round(coalesce(sum(v), 0), 2) value FROM adj
UNION ALL SELECT 'stock moves added', count(*), NULL FROM mv
UNION ALL SELECT 'moves re-timed', count(*), NULL FROM re_move
UNION ALL SELECT 'layers re-timed', count(*), NULL FROM re_svl
UNION ALL SELECT 'queue rows cleared', count(*), round(coalesce(sum(rv), 0), 2) FROM queue
UNION ALL SELECT 'move lines added to tagged moves', count(*), NULL FROM tag_noline;
\echo '== total valuation (all dates)'
SELECT round(sum(value), 2) total_after, round((SELECT sum(v) FROM adj), 2) change FROM stock_valuation_layer;

\echo '== CHECK 1 pairs still not 0 before the cut-off (expect 0)'
SELECT count(*) FROM after_pair WHERE abs(preq) >= 0.00005 OR abs(round(prev, 2)) >= 0.01;
\echo '== CHECK 2 pairs still not 0 between cut-off and opening (expect 0)'
SELECT count(*) FROM after_pair WHERE abs(beforeq) >= 0.00005 OR abs(round(beforev, 2)) >= 0.01;
\echo '== CHECK 3 open queue before cut-off (expect 0)'
SELECT count(*) FROM stock_valuation_layer l, k WHERE coalesce(l.accounting_date, l.create_date) < k.cut AND l.product_id IN (SELECT pid FROM prod)
   AND (abs(coalesce(l.remaining_qty, 0)) >= 0.00005 OR abs(coalesce(l.remaining_value, 0)) >= 0.01);
CREATE TEMP TABLE ml1 AS
SELECT x.pid, x.loc,
  coalesce(sum(x.q) FILTER (WHERE x.d < k.cut), 0) preq,
  coalesce(sum(x.q) FILTER (WHERE x.d >= k.cut AND x.mid NOT IN (SELECT id FROM ob_move) AND x.d <= coalesce(fo.at, k.no_ob_at)), 0) beforeq
  FROM (SELECT s.product_id pid, s.location_dest_id loc, s.quantity_product_uom q, s.date d, s.move_id mid FROM stock_move_line s JOIN stock_move m ON m.id = s.move_id AND m.state = 'done' AND s.state = 'done'
        UNION ALL SELECT s.product_id, s.location_id, -s.quantity_product_uom, s.date, s.move_id FROM stock_move_line s JOIN stock_move m ON m.id = s.move_id AND m.state = 'done' AND s.state = 'done') x
  CROSS JOIN k JOIN loc ON loc.id = x.loc JOIN prod p ON p.pid = x.pid LEFT JOIN fo ON fo.pid = x.pid AND fo.wid = loc.wid
 GROUP BY 1, 2;
\echo '== CHECK 4 move-line locations not 0 before cut-off / before opening (expect 0 | 0)'
SELECT count(*) FILTER (WHERE abs(preq) >= 0.00005) pre, count(*) FILTER (WHERE abs(beforeq) >= 0.00005) before_ob FROM ml1;
\echo '== CHECK 5 stock quants unchanged (expect t)'
SELECT (SELECT md5(string_agg(id || ':' || quantity || ':' || reserved_quantity || ':' || location_id, ',' ORDER BY id)) FROM stock_quant) = (SELECT h FROM quant_md5);
\echo '== CHECK 6 window changed although choice is 0/none (expect 0)'
SELECT count(*) FROM report_pair WHERE coalesce(choice, '0') IN ('0', 'none') AND (abs(window_q_new - window_q_old) >= 0.00005 OR abs(window_v_new - window_v_old) >= 0.011);
\echo '== CHECK 7 queue equals quant on pairs whose queue was cleared'
SELECT w.code, p.code, a.queueq, coalesce(t.q, 0) quant, a.queueq - coalesce(t.q, 0) diff
  FROM after_pair a JOIN prod p USING (pid) JOIN stock_warehouse w ON w.id = a.wid
  LEFT JOIN (SELECT t.pid, loc.wid, sum(t.q) q FROM quant_loc t JOIN loc ON loc.id = t.loc GROUP BY 1, 2) t USING (pid, wid)
 WHERE (a.pid, a.wid) IN (SELECT pid, wid FROM queue) ORDER BY 2;
CREATE TEMP TABLE imex_diff AS
SELECT coalesce(a.pid, b.pid) pid, coalesce(a.loc, b.loc) loc, coalesce(a.init, 0) old, coalesce(b.init, 0) new
  FROM imex0 a FULL JOIN imex1 b ON a.pid = b.pid AND a.loc = b.loc
 WHERE abs(coalesce(a.init, 0) - coalesce(b.init, 0)) >= 0.00005;
\echo '== CHECK 8 imex Initial changes: better / worse'
SELECT count(*) FILTER (WHERE abs(new) < abs(old)) better, count(*) FILTER (WHERE abs(new) >= abs(old)) worse FROM imex_diff;
SELECT l.complete_name, p.code, d.old, d.new FROM imex_diff d JOIN prod p USING (pid) JOIN loc l ON l.id = d.loc WHERE abs(d.new) >= abs(d.old) ORDER BY 1, 2 LIMIT 40;
\echo '== CHECK 9 negative-balance ledger (guard) against quant: better / same / worse'
SELECT count(*) FILTER (WHERE abs(guard_new - quant) < abs(guard_old - quant)) better,
       count(*) FILTER (WHERE abs(guard_new - quant) = abs(guard_old - quant)) same,
       count(*) FILTER (WHERE abs(guard_new - quant) > abs(guard_old - quant)) worse,
       count(*) FILTER (WHERE abs(guard_new - quant) >= 0.00005) still_differs FROM report_pair;
\echo '== exceptions: SVL pairs with choice none, or guard worse, or window changed'
SELECT * FROM report_pair WHERE choice = 'none' OR abs(guard_new - quant) > abs(guard_old - quant) OR choice IN ('A', '-B', 'A-B') ORDER BY choice, wh, code LIMIT 80;
\echo '== exceptions: move-line rows with choice none or a W entry'
SELECT l.complete_name, p.code, x.choice, x.aq pre_q, x.bq before_ob_q, x.cq after_q, x.quant FROM pl x JOIN prod p USING (pid) JOIN loc l ON l.id = x.loc WHERE x.choice <> '0' ORDER BY 3, 1, 2 LIMIT 60;

\echo '@@@PAIRS'
COPY (SELECT * FROM report_pair ORDER BY wh, code) TO STDOUT WITH CSV HEADER;
\echo '@@@LOCATIONS'
COPY (SELECT l.complete_name location, p.code, x.choice, x.aq pre_q, x.bq before_ob_q, x.cq after_q, x.quant FROM pl x JOIN prod p USING (pid) JOIN loc l ON l.id = x.loc ORDER BY 1, 2) TO STDOUT WITH CSV HEADER;
\echo '@@@END'

DO $$
DECLARE c1 int; c2 int; c3 int; c4 int; c5 boolean; c6 int; c7 int;
BEGIN
  SELECT count(*) INTO c1 FROM after_pair WHERE abs(preq) >= 0.00005 OR abs(round(prev, 2)) >= 0.01;
  SELECT count(*) INTO c2 FROM after_pair WHERE abs(beforeq) >= 0.00005 OR abs(round(beforev, 2)) >= 0.01;
  SELECT count(*) INTO c3 FROM stock_valuation_layer l, k WHERE coalesce(l.accounting_date, l.create_date) < k.cut AND l.product_id IN (SELECT pid FROM prod)
     AND (abs(coalesce(l.remaining_qty, 0)) >= 0.00005 OR abs(coalesce(l.remaining_value, 0)) >= 0.01);
  SELECT count(*) INTO c4 FROM ml1 WHERE abs(preq) >= 0.00005 OR abs(beforeq) >= 0.00005;
  SELECT (SELECT md5(string_agg(id || ':' || quantity || ':' || reserved_quantity || ':' || location_id, ',' ORDER BY id)) FROM stock_quant) = (SELECT h FROM quant_md5) INTO c5;
  SELECT count(*) INTO c6 FROM report_pair WHERE coalesce(choice, '0') IN ('0', 'none') AND (abs(window_q_new - window_q_old) >= 0.00005 OR abs(window_v_new - window_v_old) >= 0.011);
  SELECT count(*) INTO c7 FROM stock_move m, k WHERE k.zh AND m.state = 'done' AND m.date < k.ob_end AND m.product_qty <> 0 AND m.product_id IN (SELECT pid FROM prod)
     AND m.id NOT IN (SELECT id FROM ob_move)
     AND NOT EXISTS (SELECT 1 FROM stock_move_line l WHERE l.move_id = m.id AND l.quantity <> 0);
  IF c1 + c2 + c3 + c4 + c6 + c7 <> 0 OR NOT c5 THEN
    RAISE EXCEPTION 'checks failed: pre %, before-opening %, queue %, move lines %, quant unchanged %, window %, lineless moves %', c1, c2, c3, c4, c5, c6, c7;
  END IF;
  RAISE NOTICE 'mandatory checks 1-7 passed';
END $$;

-- what the touched and added rows look like now; rollback.sql refuses if any of this changed
CREATE TABLE precutoff_reset_after (tbl text, id int, data jsonb, PRIMARY KEY (tbl, id));
INSERT INTO precutoff_reset_after
SELECT 'stock_valuation_layer', l.id, jsonb_build_array(l.accounting_date, l.create_date, l.quantity, l.value, l.remaining_qty, l.remaining_value)
  FROM stock_valuation_layer l WHERE l.id IN (SELECT id FROM precutoff_reset_audit WHERE tbl = 'stock_valuation_layer'
                                              UNION SELECT id FROM precutoff_reset_insert WHERE tbl = 'stock_valuation_layer')
UNION ALL
SELECT 'stock_move', m.id, jsonb_build_array(m.date, m.reference, m.state, m.product_qty, m.product_uom_qty, m.quantity)
  FROM stock_move m WHERE m.id IN (SELECT id FROM precutoff_reset_audit WHERE tbl = 'stock_move'
                                   UNION SELECT id FROM precutoff_reset_insert WHERE tbl = 'stock_move')
UNION ALL
SELECT 'stock_move_line', s.id, jsonb_build_array(s.date, s.reference, s.quantity, s.state)
  FROM stock_move_line s WHERE s.id IN (SELECT id FROM precutoff_reset_audit WHERE tbl = 'stock_move_line'
                                        UNION SELECT id FROM precutoff_reset_insert WHERE tbl = 'stock_move_line')
UNION ALL
SELECT 'stock_picking', p.id, jsonb_build_array(p.date_done)
  FROM stock_picking p WHERE p.id IN (SELECT id FROM precutoff_reset_audit WHERE tbl = 'stock_picking');

\if :apply
  COMMIT;
  \echo 'COMMITTED'
\else
  ROLLBACK;
  \echo 'ROLLED BACK (dry run, nothing saved)'
\endif
