\set ON_ERROR_STOP 1
-- STATUS 2026-12-11: NOT in effect anywhere. Never run on prod (cluster guard = UAT). Any UAT run before
-- 2026-12-09 was wiped by the UAT refresh from prod that day. Checked 2026-12-11: UAT == prod, 252 April
-- unbuild docs, 228 unbalanced, 227 fixable by this script, gap -43,318.85. Waits accounting's decision.
-- Unbuild April 2026: component (child) layers scaled pro rata so that
-- sum(child value) = sum(value of everything unbuilt). UAT only.
-- Children valued 0 stay at 0 (accounting decision 2026-12-04); the other children take the whole parent value.
-- Skipped: docs whose children are all 0, one-sided docs.
BEGIN;
SET LOCAL lock_timeout='15s';
DO $$ BEGIN IF (SELECT system_identifier FROM pg_control_system()) IS DISTINCT FROM 7648189425599078439 THEN RAISE EXCEPTION 'not the UAT cluster'; END IF; END $$;

CREATE TEMP TABLE lay AS
SELECT m.unbuild_id uid, l.id lid, l.quantity q, l.value v, l.remaining_qty rq, l.remaining_value rv,
       l.accounting_date ad, l.account_move_id am
FROM stock_move m JOIN stock_valuation_layer l ON l.stock_move_id = m.id
WHERE m.unbuild_id IS NOT NULL AND m.state = 'done';

CREATE TEMP TABLE doc AS
SELECT uid, -sum(v) FILTER (WHERE q < 0) parent, sum(v) FILTER (WHERE q > 0) child,
       count(*) FILTER (WHERE q > 0 AND v = 0) zero_child, count(*) FILTER (WHERE q = 0) q0,
       min(ad) mn, max(ad) mx
FROM lay GROUP BY 1;

\echo -- skipped docs (April, unbalanced, not fixable by the rule)
SELECT u.name, round(d.parent::numeric,2) parent, round(d.child::numeric,2) child, d.zero_child,
       CASE WHEN d.parent IS NULL OR d.child IS NULL THEN 'one-sided'
            WHEN d.child <= 0 THEN 'all children at 0'
            ELSE 'other' END why
FROM doc d JOIN mrp_unbuild u ON u.id = d.uid
WHERE d.mn >= '2026-03-30 17:00' AND d.mn < '2026-04-30 17:00'
  AND (d.parent IS NULL OR d.child IS NULL OR (abs(d.child - d.parent) > 1 AND (d.parent <= 0 OR d.child <= 0 OR d.q0 > 0 OR d.mx >= '2026-04-30 17:00')))
ORDER BY 1;

DELETE FROM doc WHERE NOT (mn >= '2026-03-30 17:00' AND mx < '2026-04-30 17:00')
   OR parent IS NULL OR child IS NULL OR parent <= 0 OR child <= 0
   OR q0 > 0 OR abs(child - parent) <= 1;

CREATE TEMP TABLE t AS
SELECT l.uid, l.lid, l.q, l.v old_value, l.rq, l.rv, l.am,
       round((l.v * d.parent / d.child)::numeric, 2) new_value,
       row_number() OVER (PARTITION BY l.uid ORDER BY l.v DESC, l.lid) rn
FROM lay l JOIN doc d ON d.uid = l.uid WHERE l.q > 0 AND l.v <> 0;  -- children at 0 stay at 0
-- rounding residual goes to the largest child layer of each doc
UPDATE t SET new_value = t.new_value + r.resid
FROM (SELECT t.uid, round(d.parent::numeric,2) - sum(t.new_value) resid FROM t JOIN doc d ON d.uid = t.uid GROUP BY t.uid, d.parent) r
WHERE r.uid = t.uid AND t.rn = 1;

DO $$ BEGIN
 IF EXISTS (SELECT 1 FROM t WHERE new_value IS NULL OR new_value <= 0) THEN RAISE EXCEPTION 'bad target'; END IF;
 IF EXISTS (SELECT 1 FROM t WHERE am IS NOT NULL) THEN RAISE EXCEPTION 'layer tied to a journal entry'; END IF;
END $$;

\echo -- what will change
SELECT count(DISTINCT uid) docs, count(*) layers, round(sum(old_value)::numeric,2) old_sum, sum(new_value) new_sum,
       round(sum(new_value - old_value)::numeric,2) delta,
       count(DISTINCT uid) FILTER (WHERE new_value < old_value) docs_down, count(*) FILTER (WHERE rq > 0) with_remaining
FROM t;

CREATE TEMP TABLE chk AS SELECT md5(string_agg(id::text||value::text||quantity::text, ',' ORDER BY id)) h
FROM stock_valuation_layer WHERE id NOT IN (SELECT lid FROM t);

UPDATE stock_valuation_layer l SET
  value = t.new_value,
  unit_cost = t.new_value / NULLIF(t.q, 0),
  remaining_value = CASE WHEN coalesce(l.remaining_qty,0) > 0 AND t.q > 0
       THEN l.remaining_value + (t.new_value - t.old_value) * l.remaining_qty / t.q ELSE l.remaining_value END,
  write_date = now() AT TIME ZONE 'UTC'
FROM t WHERE l.id = t.lid;

\echo -- other layers untouched (expect t)
SELECT (SELECT md5(string_agg(id::text||value::text||quantity::text, ',' ORDER BY id)) FROM stock_valuation_layer WHERE id NOT IN (SELECT lid FROM t)) = (SELECT h FROM chk) others_unchanged;

\echo -- after: April unbuilds
WITH g AS (SELECT m.unbuild_id uid, -sum(l.value) FILTER (WHERE l.quantity<0) parent, sum(l.value) FILTER (WHERE l.quantity>0) child, min(l.accounting_date) mn
  FROM stock_move m JOIN stock_valuation_layer l ON l.stock_move_id=m.id WHERE m.unbuild_id IS NOT NULL AND m.state='done' GROUP BY 1)
SELECT count(*) docs, count(*) FILTER (WHERE abs(child-parent)<=0.01) balanced_exact, count(*) FILTER (WHERE abs(child-parent)>1) unbalanced,
       round(sum(child-parent) FILTER (WHERE abs(child-parent)>1)::numeric,2) gap_left,
       count(*) FILTER (WHERE parent IS NULL OR child IS NULL) one_sided
FROM g WHERE mn >= '2026-03-30 17:00' AND mn < '2026-04-30 17:00';

\echo -- remaining_value never negative on fixed layers (expect 0)
SELECT count(*) FROM stock_valuation_layer l JOIN t ON t.lid=l.id WHERE l.remaining_value < 0;

\if :{?APPLY}
COMMIT;
\else
ROLLBACK;
\endif
