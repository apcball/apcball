"""SQL text: extraction and the Phase 0 checks (apply/rollback live below)."""
import re

CUTOFF_SQL = "'2026-03-30 17:00:00'"
_TIMESTAMP = re.compile(r"\d{4}-\d\d-\d\d \d\d:\d\d:\d\d")


def _timestamp(text):
    if not _TIMESTAMP.fullmatch(text):
        raise ValueError("not a 'YYYY-MM-DD HH:MM:SS' timestamp: %r" % text)
    return "'%s'" % text


def _copy(query):
    return "COPY (\n%s\n) TO STDOUT WITH CSV HEADER;\n" % query.strip()


def extract_layers(end_utc, has_replay_tables):
    """Layers from the cut-off up to ``end_utc`` (UTC, exclusive) as CSV."""
    value, join, skip = "l.value", "", ""
    if has_replay_tables:
        value = "COALESCE(o.value, l.value)"
        join = "LEFT JOIN fifo_replay_orig o ON o.layer_id = l.id"
        skip = ("AND NOT EXISTS (SELECT 1 FROM fifo_replay_insert i "
                "WHERE i.layer_id = l.id)")
    return _copy("""
SELECT l.id, l.product_id, l.warehouse_id AS wh_id, l.quantity AS qty,
       %(value)s AS value,
       COALESCE(l.accounting_date, l.create_date) AS acc, l.create_date AS created,
       l.stock_move_id AS move_id, l.stock_valuation_layer_id AS parent_id,
       pl.quantity AS parent_qty, l.stock_landed_cost_id AS lc_id,
       l.account_move_id, l.locked,
       translate(COALESCE(NULLIF(m.reference, ''), NULLIF(l.description, ''), ''),
                 E'\\n\\r', '  ') AS ref,
       sl.usage AS src_usage, dl.usage AS dst_usage, m.origin_returned_move_id,
       m.production_id, m.raw_material_production_id, m.unbuild_id
  FROM stock_valuation_layer l
  LEFT JOIN stock_valuation_layer pl ON pl.id = l.stock_valuation_layer_id
  LEFT JOIN stock_move m ON m.id = l.stock_move_id
  LEFT JOIN stock_location sl ON sl.id = m.location_id
  LEFT JOIN stock_location dl ON dl.id = m.location_dest_id
  %(join)s
 WHERE COALESCE(l.accounting_date, l.create_date) >= %(cutoff)s
   AND COALESCE(l.accounting_date, l.create_date) < %(end)s
   %(skip)s
 ORDER BY l.id
""" % dict(value=value, join=join, skip=skip, cutoff=CUTOFF_SQL, end=_timestamp(end_utc)))


def extract_lc_lines():
    return _copy("""
SELECT a.cost_id, a.move_id, SUM(a.additional_landed_cost) AS total
  FROM stock_valuation_adjustment_lines a
  JOIN stock_landed_cost c ON c.id = a.cost_id AND c.state = 'done'
 WHERE a.move_id IS NOT NULL
 GROUP BY a.cost_id, a.move_id
""")


def extract_names():
    return _copy("""
SELECT 'product' AS kind, id, COALESCE(default_code, '') AS code FROM product_product
UNION ALL
SELECT 'warehouse', id, code FROM stock_warehouse
""")


# -- Phase 0 checks (read only) -------------------------------------------

_ACC = "COALESCE(l.accounting_date, l.create_date)"
_WINDOW = "%s >= %s" % (_ACC, CUTOFF_SQL)
_MONTH = "to_char(%s + interval '7 hour', 'YYYY-MM')" % _ACC
_DAY = "(%s + interval '7 hour')::date" % _ACC
_MOVES = """
  FROM stock_valuation_layer l
  JOIN stock_move m ON m.id = l.stock_move_id
  JOIN stock_location sl ON sl.id = m.location_id
  JOIN stock_location dl ON dl.id = m.location_dest_id
"""
_ORDERS = """
  SELECT CASE WHEN COALESCE(m.production_id, m.raw_material_production_id) IS NOT NULL
              THEN 'mo:' || COALESCE(m.production_id, m.raw_material_production_id)
              ELSE 'ub:' || m.unbuild_id END AS mo_key,
         CASE WHEN l.quantity < 0 AND (m.raw_material_production_id IS NOT NULL
                   OR (m.unbuild_id IS NOT NULL AND dl.usage = 'production')) THEN 'consume'
              WHEN l.quantity > 0 AND (m.production_id IS NOT NULL
                   OR (m.unbuild_id IS NOT NULL AND sl.usage = 'production')) THEN 'produce'
         END AS side,
         %s AS day, l.id AS layer_id
  %s
  WHERE %s AND l.quantity <> 0
""" % (_DAY, _MOVES, _WINDOW)


def _orders(having):
    return """
SELECT mo_key, count(*) FILTER (WHERE side = 'consume') AS consumed,
       count(*) FILTER (WHERE side = 'produce') AS produced,
       min(layer_id) AS first_layer
  FROM (%s) o WHERE side IS NOT NULL
 GROUP BY mo_key HAVING %s ORDER BY mo_key""" % (_ORDERS, having)


CHECKS = {
    "vacuum_layers": """
SELECT %s AS month, count(*) AS rows, round(sum(l.value), 2) AS value
  FROM stock_valuation_layer l
  JOIN stock_valuation_layer pl ON pl.id = l.stock_valuation_layer_id
 WHERE %s AND l.quantity = 0 AND l.stock_landed_cost_id IS NULL
   AND l.account_move_id IS NULL AND pl.quantity < 0
 GROUP BY 1 ORDER BY 1""" % (_MONTH, _WINDOW),
    "future_dated": """
SELECT l.id, l.product_id, l.warehouse_id, l.quantity, l.value, %s AS acc, l.description
  FROM stock_valuation_layer l
 WHERE %s > (now() AT TIME ZONE 'utc') + interval '1 day'
 ORDER BY acc, l.id""" % (_ACC, _ACC),
    "year_wrong": """
SELECT l.id, l.product_id, l.warehouse_id, %s AS acc, l.create_date, l.description
  FROM stock_valuation_layer l
 WHERE abs(extract(epoch FROM (%s - l.create_date))) > 180 * 86400
   AND l.create_date >= %s
 ORDER BY l.id""" % (_ACC, _ACC, CUTOFF_SQL),
    "unbalanced_moves": """
SELECT m.id AS move_id, m.reference, count(*) AS layers, sum(l.quantity) AS net_qty
%s
 WHERE %s AND l.quantity <> 0
   AND sl.usage IN ('internal', 'transit') AND dl.usage IN ('internal', 'transit')
 GROUP BY m.id, m.reference
HAVING abs(sum(l.quantity)) > 0.0001
 ORDER BY m.id""" % (_MOVES, _WINDOW),
    "mixed_sign_moves": """
SELECT src, dst, count(*) AS moves, min(move_id) AS example_move
  FROM (SELECT m.id AS move_id, sl.usage AS src, dl.usage AS dst %s
         WHERE %s AND l.quantity <> 0
           AND NOT (sl.usage IN ('internal', 'transit')
                    AND dl.usage IN ('internal', 'transit'))
         GROUP BY m.id, sl.usage, dl.usage
        HAVING bool_or(l.quantity > 0) AND bool_or(l.quantity < 0)) x
 GROUP BY src, dst ORDER BY 3 DESC""" % (_MOVES, _WINDOW),
    "cancelled_move_layers": """
SELECT count(*) AS layers, round(sum(l.quantity), 2) AS qty, round(sum(l.value), 2) AS value
  FROM stock_valuation_layer l JOIN stock_move m ON m.id = l.stock_move_id
 WHERE %s AND m.state = 'cancel'""" % _WINDOW,
    "mo_without_output": _orders("count(*) FILTER (WHERE side = 'produce') = 0"),
    "output_without_component": _orders("count(*) FILTER (WHERE side = 'consume') = 0"),
    "late_component": _orders(
        "max(day) FILTER (WHERE side = 'consume') > "
        "min(day) FILTER (WHERE side = 'produce')"),
    "lc_without_line": """
SELECT l.id, l.stock_landed_cost_id, l.stock_move_id, l.value
  FROM stock_valuation_layer l
 WHERE %s AND l.stock_landed_cost_id IS NOT NULL
   AND NOT EXISTS (SELECT 1 FROM stock_valuation_adjustment_lines a
                    WHERE a.cost_id = l.stock_landed_cost_id
                      AND a.move_id = l.stock_move_id)
 ORDER BY l.id""" % _WINDOW,
    "value_only_by_origin": """
SELECT (l.account_move_id IS NOT NULL) AS has_gl, (l.stock_move_id IS NOT NULL) AS has_move,
       left(regexp_replace(COALESCE(l.description, ''), '[0-9]+', '#', 'g'), 40) AS prefix,
       count(*) AS rows, round(sum(l.value), 2) AS value, min(l.id) AS example_layer
  FROM stock_valuation_layer l
 WHERE %s AND l.quantity = 0 AND l.stock_landed_cost_id IS NULL
 GROUP BY 1, 2, 3 ORDER BY 4 DESC, 3 LIMIT 100""" % _WINDOW,
    "precutoff_open_queue": """
SELECT l.id, l.product_id, l.warehouse_id, l.remaining_qty, l.remaining_value
  FROM stock_valuation_layer l
 WHERE %s < %s AND l.remaining_qty <> 0
 ORDER BY l.id""" % (_ACC, CUTOFF_SQL),
    "transit_shapes": """
SELECT sl.usage AS src, dl.usage AS dst, count(DISTINCT m.id) AS moves, count(*) AS layers,
       count(*) FILTER (WHERE l.quantity > 0) AS ins,
       count(*) FILTER (WHERE l.quantity < 0) AS outs
%s
 WHERE %s AND l.quantity <> 0 AND (sl.usage = 'transit' OR dl.usage = 'transit')
 GROUP BY 1, 2 ORDER BY 3 DESC""" % (_MOVES, _WINDOW),
    "window_qty_vs_quant": """
SELECT COALESCE(s.product_id, q.product_id) AS product_id,
       COALESCE(s.warehouse_id, q.warehouse_id) AS warehouse_id,
       COALESCE(s.qty, 0) AS svl_qty, COALESCE(q.qty, 0) AS quant_qty
  FROM (SELECT l.product_id, l.warehouse_id, sum(l.quantity) AS qty
          FROM stock_valuation_layer l
         WHERE %s AND l.warehouse_id IS NOT NULL GROUP BY 1, 2) s
  FULL JOIN (SELECT sq.product_id, loc.warehouse_id, sum(sq.quantity) AS qty
               FROM stock_quant sq JOIN stock_location loc ON loc.id = sq.location_id
              WHERE loc.usage IN ('internal', 'transit') AND loc.warehouse_id IS NOT NULL
              GROUP BY 1, 2) q
    ON q.product_id = s.product_id AND q.warehouse_id = s.warehouse_id
 WHERE abs(COALESCE(s.qty, 0) - COALESCE(q.qty, 0)) > 0.001
 ORDER BY 2, 1""" % _WINDOW,
    "modules_state": """
SELECT name, state, latest_version FROM ir_module_module
 WHERE name IN ('stock_fifo_by_location', 'stock_fifo_by_warehouse_recal',
                'buz_stock_count_adjust', 'buz_valuation_regenerate',
                'buz_stock_freeze', 'buz_mrp_period_cost_allocation')
 ORDER BY name""",
    "lock_dates": """
SELECT id, period_lock_date, fiscalyear_lock_date, tax_lock_date
  FROM res_company ORDER BY id""",
}
