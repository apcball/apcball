"""SQL text: extraction, fingerprint, apply / cutover / rollback, Phase 0 checks."""
import re
from collections import defaultdict
from decimal import Decimal

from fifo_replay.model import apply_month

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


def precutoff_products():
    """Products that still hold an open queue from before the cut-off."""
    return """COPY (
SELECT DISTINCT product_id FROM stock_valuation_layer
 WHERE COALESCE(accounting_date, create_date) < %s AND remaining_qty <> 0
) TO STDOUT;
""" % CUTOFF_SQL


# -- writing ----------------------------------------------------------------

_RUN_NAME = re.compile(r"[A-Za-z0-9_-]+")
_MONTH_NAME = re.compile(r"\d{4}-\d\d")
_FINGERPRINT = re.compile(r"[0-9a-f]{32}")

_FINGERPRINT_QUERY = """SELECT md5(COALESCE(string_agg(concat_ws('|',
    id, COALESCE(quantity::text, ''), COALESCE(value::text, ''),
    COALESCE(accounting_date::text, ''), COALESCE(stock_move_id::text, ''),
    COALESCE(warehouse_id::text, ''), COALESCE(stock_valuation_layer_id::text, '')),
    ';' ORDER BY id), ''))
  FROM stock_valuation_layer
 WHERE COALESCE(accounting_date, create_date) < %s"""

_TABLES = """
CREATE TABLE IF NOT EXISTS fifo_replay_run (
    seq serial, name text PRIMARY KEY, kind text, month text,
    created timestamp DEFAULT (now() AT TIME ZONE 'utc'), rolled_back timestamp);
CREATE TABLE IF NOT EXISTS fifo_replay_orig (
    layer_id int PRIMARY KEY, value numeric, unit_cost numeric, remaining_qty numeric,
    remaining_value numeric, origin_remaining_qty numeric,
    origin_remaining_value numeric, origin_valuation_layer_id int);
CREATE TABLE IF NOT EXISTS fifo_replay_backup (
    id serial PRIMARY KEY, run_name text, layer_id int, action text, row_data jsonb,
    written jsonb);
CREATE TABLE IF NOT EXISTS fifo_replay_insert (
    layer_id int PRIMARY KEY, run_name text, month text, product_id int);
"""

# The replay rewrites closed months on purpose: it passes the month lock of
# buz_valuation_lock for its own transaction only.
_BEGIN = """BEGIN;
SET LOCAL lock_timeout = '30s';
SET LOCAL buz.valuation_lock_bypass = 'on';
LOCK TABLE stock_valuation_layer IN SHARE ROW EXCLUSIVE MODE;
"""


def _name(run_name):
    if not _RUN_NAME.fullmatch(run_name):
        raise ValueError("run name may use letters, digits, _ and - only: %r" % run_name)
    return run_name


def _abort_if(condition, message):
    return ("DO $fifo$ BEGIN IF %s THEN RAISE EXCEPTION '%s'; END IF; END $fifo$;\n"
            % (condition, message))


def fingerprint_sql(end_utc):
    """Hash of everything that decides a replay up to ``end_utc``.

    Queue columns and write_date are left out: the live engine changes them on
    old receipts all the time.
    """
    return _FINGERPRINT_QUERY % _timestamp(end_utc)


def _copy_in(table, rows):
    lines = ["COPY %s FROM stdin;" % table]
    lines.extend(
        "\t".join("\\N" if cell is None else str(cell) for cell in row) for row in rows)
    lines.append("\\.")
    return "\n".join(lines) + "\n"


def drift_query():
    """Replayed layers whose value is neither the original nor what a run wrote."""
    return """SELECT o.layer_id FROM fifo_replay_orig o
  JOIN stock_valuation_layer l ON l.id = o.layer_id
  LEFT JOIN LATERAL (
        SELECT (b.written->>'value')::numeric AS value
          FROM fifo_replay_backup b JOIN fifo_replay_run r ON r.name = b.run_name
         WHERE b.layer_id = o.layer_id AND b.action = 'update' AND r.rolled_back IS NULL
         ORDER BY b.id DESC LIMIT 1) w ON true
 WHERE l.value IS DISTINCT FROM o.value AND l.value IS DISTINCT FROM w.value
 ORDER BY o.layer_id"""


def _refuse_undecided(result, wanted):
    rows = [i.layer_id for i in result.issues
            if i.code == "manual_undecided"
            and wanted(result.deferred.get(i.layer_id, i.month))]
    if rows:
        raise ValueError("manual value rows without a decision: %s" % rows[:20])


def _header(run_name, kind, month, fingerprint, end_utc):
    if not _FINGERPRINT.fullmatch(fingerprint):
        raise ValueError("not an md5 fingerprint: %r" % fingerprint)
    if not _MONTH_NAME.fullmatch(month):
        raise ValueError("month must be YYYY-MM: %r" % month)
    return (
        _BEGIN + _TABLES
        + _abort_if("EXISTS (SELECT 1 FROM fifo_replay_run WHERE name = '%s')" % run_name,
                    "run name %s is already used" % run_name)
        + _abort_if("(%s) <> '%s'" % (fingerprint_sql(end_utc), fingerprint),
                    "valuation layers changed since the dry run, run dry again")
        + "INSERT INTO fifo_replay_run (name, kind, month) VALUES ('%s', '%s', '%s');\n"
        % (run_name, kind, month)
        + "CREATE TEMP TABLE fifo_totals ON COMMIT DROP AS\n"
          "    SELECT sum(quantity) AS quantity FROM stock_valuation_layer;\n")


def _keep_originals(source):
    """Snapshot the first-ever state, and the current state for this run."""
    return """INSERT INTO fifo_replay_orig
SELECT l.id, l.value, l.unit_cost, l.remaining_qty, l.remaining_value,
       l.origin_remaining_qty, l.origin_remaining_value, l.origin_valuation_layer_id
  FROM stock_valuation_layer l
 WHERE l.id IN (SELECT layer_id FROM %(source)s)
   AND l.id NOT IN (SELECT layer_id FROM fifo_replay_insert)
ON CONFLICT (layer_id) DO NOTHING;
INSERT INTO fifo_replay_backup (run_name, layer_id, action, row_data)
SELECT '%%(run)s', l.id, 'update', to_jsonb(l)
  FROM stock_valuation_layer l
 WHERE l.id IN (SELECT layer_id FROM %(source)s)
   AND NOT EXISTS (SELECT 1 FROM fifo_replay_backup b
                    WHERE b.run_name = '%%(run)s' AND b.layer_id = l.id
                      AND b.action = 'update');
""" % dict(source=source)


def _update(source, assignments):
    return """DO $fifo$
DECLARE changed bigint;
BEGIN
    UPDATE stock_valuation_layer l SET %(assignments)s, write_date = now() AT TIME ZONE 'utc'
      FROM %(source)s n WHERE n.layer_id = l.id;
    GET DIAGNOSTICS changed = ROW_COUNT;
    IF changed <> (SELECT count(*) FROM %(source)s) THEN
        RAISE EXCEPTION 'updated %% rows of %(source)s, expected another number', changed;
    END IF;
END $fifo$;
""" % dict(source=source, assignments=assignments)


def _write_values(run_name, months, result, layers):
    """Values of the layers in ``months`` plus their landed-cost inserts."""
    targets = sorted(
        (layer.id, result.values[layer.id]) for layer in layers
        if apply_month(result, layer) in months and layer.id in result.values
        and not layer.frozen)
    script = ["CREATE TEMP TABLE fifo_value (layer_id int PRIMARY KEY, value numeric)"
              " ON COMMIT DROP;\n",
              _copy_in("fifo_value", targets),
              _abort_if(
                  "EXISTS (SELECT 1 FROM stock_valuation_layer l JOIN fifo_value n"
                  " ON n.layer_id = l.id WHERE l.account_move_id IS NOT NULL"
                  " OR l.locked IS TRUE)",
                  "a target layer is locked or has a journal entry"),
              _keep_originals("fifo_value") % dict(run=run_name),
              _update("fifo_value",
                      "value = n.value, unit_cost = CASE WHEN l.quantity <> 0"
                      " THEN n.value / l.quantity ELSE l.unit_cost END")]
    for month in sorted(months):
        blocked = [str(int(product)) for product, since in sorted(result.blocked.items())
                   if month >= since]
        keep = " AND i.product_id NOT IN (%s)" % ", ".join(blocked) if blocked else ""
        script.append("""INSERT INTO fifo_replay_backup (run_name, layer_id, action, row_data)
SELECT '%(run)s', l.id, 'delete', to_jsonb(l) || jsonb_build_object('_insert', to_jsonb(i))
  FROM fifo_replay_insert i JOIN stock_valuation_layer l ON l.id = i.layer_id
 WHERE i.month = '%(month)s'%(keep)s;
DELETE FROM stock_valuation_layer WHERE id IN (
    SELECT layer_id FROM fifo_replay_backup
     WHERE run_name = '%(run)s' AND action = 'delete');
DELETE FROM fifo_replay_insert WHERE layer_id IN (
    SELECT layer_id FROM fifo_replay_backup
     WHERE run_name = '%(run)s' AND action = 'delete');
""" % dict(run=run_name, month=month, keep=keep))
    for row in result.inserts:
        if row.month in months:
            script.append(_insert_layer(run_name, row.month, row))
    return "".join(script)


def _insert_layer(run_name, month, row):
    """Copy the parent landed-cost row into a quantity-0 row for another warehouse."""
    values = dict(
        run=run_name, month=month, parent=int(row.parent_id), wh=int(row.wh_id),
        product=int(row.product_id), lc=int(row.lc_id), move=int(row.move_id),
        value=Decimal(row.value), acc=row.acc.strftime("%Y-%m-%d %H:%M:%S.%f"))
    return """WITH created AS (
    INSERT INTO stock_valuation_layer
    SELECT r.* FROM (
        SELECT to_jsonb(p) || jsonb_build_object(
            'id', nextval(pg_get_serial_sequence('stock_valuation_layer', 'id')),
            'warehouse_id', %(wh)s,
            'location_id', (SELECT lot_stock_id FROM stock_warehouse WHERE id = %(wh)s),
            'quantity', 0, 'value', %(value)s, 'unit_cost', 0,
            'remaining_qty', 0, 'remaining_value', 0,
            'origin_remaining_qty', 0, 'origin_remaining_value', 0,
            'origin_valuation_layer_id', NULL, 'account_move_id', NULL,
            'account_move_line_id', NULL, 'locked', false,
            'stock_landed_cost_id', %(lc)s, 'stock_move_id', %(move)s,
            'accounting_date', '%(acc)s', 'create_date', '%(acc)s',
            'write_date', now() AT TIME ZONE 'utc',
            'description', 'FIFO replay landed cost share (%(run)s)') AS data
          FROM stock_valuation_layer p WHERE p.id = %(parent)s) s,
        LATERAL jsonb_populate_record(NULL::stock_valuation_layer, s.data) r
    RETURNING id)
INSERT INTO fifo_replay_insert (layer_id, run_name, month, product_id)
SELECT id, '%(run)s', '%(month)s', %(product)s FROM created;
""" % values + _abort_if(
        "NOT EXISTS (SELECT 1 FROM stock_valuation_layer WHERE id = %s)" % values["parent"],
        "parent layer %s of a landed cost share is gone" % values["parent"])


_MONTH_OF_LAYER = """GREATEST(to_char(
    COALESCE(l.accounting_date, l.create_date) + interval '7 hour', 'YYYY-MM'), '2026-04')"""


def _restore_blocked(run_name, result):
    """Give a blocked product back what earlier runs wrote from its block month on.

    Those values come from a replay that no longer holds: the replay of a
    blocked product computes nothing to replace them with.
    """
    return "".join([
        "CREATE TEMP TABLE fifo_blocked (product_id int PRIMARY KEY, since text)"
        " ON COMMIT DROP;\n",
        _copy_in("fifo_blocked", sorted(result.blocked.items())),
        """CREATE TEMP TABLE fifo_restore ON COMMIT DROP AS
SELECT o.layer_id FROM fifo_replay_orig o
  JOIN stock_valuation_layer l ON l.id = o.layer_id
  JOIN fifo_blocked b ON b.product_id = l.product_id
 WHERE l.value IS DISTINCT FROM o.value
   AND (%(month)s >= b.since OR EXISTS (
        SELECT 1 FROM fifo_replay_backup k JOIN fifo_replay_run r ON r.name = k.run_name
         WHERE k.layer_id = l.id AND r.rolled_back IS NULL AND r.month >= b.since));
""" % dict(month=_MONTH_OF_LAYER),
        _keep_originals("fifo_restore") % dict(run=run_name),
        """UPDATE stock_valuation_layer l
   SET value = o.value, unit_cost = o.unit_cost, write_date = now() AT TIME ZONE 'utc'
  FROM fifo_restore n JOIN fifo_replay_orig o ON o.layer_id = n.layer_id
 WHERE l.id = n.layer_id;
INSERT INTO fifo_replay_backup (run_name, layer_id, action, row_data)
SELECT '%(run)s', l.id, 'delete', to_jsonb(l) || jsonb_build_object('_insert', to_jsonb(i))
  FROM fifo_replay_insert i JOIN stock_valuation_layer l ON l.id = i.layer_id
  JOIN fifo_blocked b ON b.product_id = i.product_id AND i.month >= b.since;
DELETE FROM stock_valuation_layer WHERE id IN (
    SELECT layer_id FROM fifo_replay_backup
     WHERE run_name = '%(run)s' AND action = 'delete');
DELETE FROM fifo_replay_insert WHERE layer_id IN (
    SELECT layer_id FROM fifo_replay_backup
     WHERE run_name = '%(run)s' AND action = 'delete');
SELECT layer_id AS restored_layer_of_blocked_product FROM fifo_restore ORDER BY 1;
SELECT layer_id AS removed_landed_cost_share FROM fifo_replay_backup
 WHERE run_name = '%(run)s' AND action = 'delete' ORDER BY 1;
""" % dict(run=run_name)])


def _record_written(run_name):
    """Remember what the run left behind, so rollback can tell later changes."""
    return ("UPDATE fifo_replay_backup b SET written = to_jsonb(l)"
            " FROM stock_valuation_layer l WHERE b.run_name = '%s'"
            " AND b.action = 'update' AND l.id = b.layer_id;\n" % run_name)


def _footer():
    return (_abort_if(
        "(SELECT sum(quantity) FROM stock_valuation_layer)"
        " IS DISTINCT FROM (SELECT quantity FROM fifo_totals)",
        "total quantity changed") + "COMMIT;\n")


def apply_sql(run_name, month, result, layers, fingerprint, end_utc):
    """One transaction writing the values of one month."""
    _name(run_name)
    _refuse_undecided(result, lambda m: m == month)
    return (_header(run_name, "apply", month, fingerprint, end_utc)
            + _restore_blocked(run_name, result)
            + _check_settled(month, result, layers)
            + _write_values(run_name, {month}, result, layers)
            + _record_written(run_name)
            + _footer())


def _queue_rows(result, layers):
    """(layer, remaining qty/value, origin qty/value, new origin link, relink)."""
    lots = {lot.layer_id: lot for lot in result.queue}
    origins = defaultdict(lambda: [Decimal(0), Decimal(0)])
    for lot in result.queue:
        origins[lot.root_id][0] += lot.qty
        origins[lot.root_id][1] += lot.value
    rows = []
    for layer in sorted(layers, key=lambda l: l.id):
        if layer.product_id in result.blocked:
            continue
        lot = lots.get(layer.id)
        origin_qty, origin_value = origins.get(layer.id, (0, 0))
        link, relink = None, False
        if layer.id in origins:  # a cost origin points nowhere
            relink = True
        elif lot is not None:
            link, relink = lot.root_id, True
        rows.append((layer.id, lot.qty if lot else 0, lot.value if lot else 0,
                     origin_qty, origin_value, link, "t" if relink else "f"))
    return rows


def _check_settled(from_month, result, layers):
    """Abort unless the months before ``from_month`` already hold the replay.

    The queue written by a cutover agrees with the book only then.
    """
    settled = sorted(
        (layer.id, result.values[layer.id]) for layer in layers
        if apply_month(result, layer) < from_month and layer.id in result.values
        and not layer.frozen and layer.product_id not in result.blocked)
    shares = defaultdict(Decimal)
    for row in result.inserts:
        if row.month < from_month and row.product_id not in result.blocked:
            shares[row.product_id] += row.value
    blocked = [str(int(product)) for product in sorted(result.blocked)]
    skip = " AND i.product_id NOT IN (%s)" % ", ".join(blocked) if blocked else ""
    message = "an earlier month does not hold the replay yet, apply it first"
    return "".join([
        "CREATE TEMP TABLE fifo_settled (layer_id int PRIMARY KEY, value numeric)"
        " ON COMMIT DROP;\n",
        _copy_in("fifo_settled", settled),
        "CREATE TEMP TABLE fifo_shares (product_id int PRIMARY KEY, value numeric)"
        " ON COMMIT DROP;\n",
        _copy_in("fifo_shares", sorted(shares.items())),
        _abort_if(
            "EXISTS (SELECT 1 FROM fifo_settled n LEFT JOIN stock_valuation_layer l"
            " ON l.id = n.layer_id WHERE l.id IS NULL OR abs(l.value - n.value) > 0.01)",
            message),
        _abort_if(
            "EXISTS (SELECT 1 FROM fifo_shares n FULL JOIN ("
            "SELECT i.product_id, sum(l.value) AS value FROM fifo_replay_insert i"
            " JOIN stock_valuation_layer l ON l.id = i.layer_id"
            " WHERE i.month < '%s'%s GROUP BY i.product_id) h USING (product_id)"
            " WHERE abs(COALESCE(n.value, 0) - COALESCE(h.value, 0)) > 0.01)"
            % (from_month, skip), message),
    ])


def cutover_sql(run_name, from_month, result, layers, fingerprint, end_utc, *,
                zero_precutoff=False):
    """One transaction writing every value from ``from_month`` on, and the queue."""
    _name(run_name)
    _refuse_undecided(result, lambda m: m >= from_month)
    months = {apply_month(result, layer) for layer in layers}
    months |= {row.month for row in result.inserts}
    months = {month for month in months if month >= from_month} | {from_month}
    script = [
        _header(run_name, "cutover", from_month, fingerprint, end_utc),
        _restore_blocked(run_name, result),
        _check_settled(from_month, result, layers),
        _write_values(run_name, months, result, layers),
        "CREATE TEMP TABLE fifo_queue (layer_id int PRIMARY KEY, remaining_qty numeric,"
        " remaining_value numeric, origin_qty numeric, origin_value numeric,"
        " origin_id int, relink boolean) ON COMMIT DROP;\n",
        _copy_in("fifo_queue", _queue_rows(result, layers)),
        _keep_originals("fifo_queue") % dict(run=run_name),
        _update("fifo_queue",
                "remaining_qty = n.remaining_qty, remaining_value = n.remaining_value,"
                " origin_remaining_qty = n.origin_qty,"
                " origin_remaining_value = n.origin_value,"
                " origin_valuation_layer_id = CASE WHEN n.relink THEN n.origin_id"
                " ELSE l.origin_valuation_layer_id END"),
    ]
    if zero_precutoff:
        script.extend([
            "CREATE TEMP TABLE fifo_old ON COMMIT DROP AS SELECT id AS layer_id"
            " FROM stock_valuation_layer WHERE COALESCE(accounting_date, create_date) < %s"
            " AND (remaining_qty <> 0 OR remaining_value <> 0);\n" % CUTOFF_SQL,
            _keep_originals("fifo_old") % dict(run=run_name),
            _update("fifo_old", "remaining_qty = 0, remaining_value = 0"),
        ])
    script.extend([_record_written(run_name), _footer()])
    return "".join(script)


def rollback_sql(run_name):
    """Undo one run.

    An apply gives back values only: the queue has been the live engine's all
    along. Refused when a newer run holds the same layers, or when anything the
    run wrote has been changed since.
    """
    run = _name(run_name)
    queue = ("remaining_qty", "remaining_value", "origin_remaining_qty",
             "origin_remaining_value", "origin_valuation_layer_id")
    restore = ", ".join(
        ["value = r.value", "unit_cost = r.unit_cost",
         "write_date = now() AT TIME ZONE 'utc'"]
        + ["%s = CASE WHEN u.kind = 'cutover' THEN r.%s ELSE l.%s END" % (c, c, c)
           for c in queue])
    queue_changed = " OR ".join("l.%s IS DISTINCT FROM w.%s" % (c, c) for c in queue)
    return (
        _BEGIN
        + _abort_if(
            "NOT EXISTS (SELECT 1 FROM fifo_replay_run WHERE name = '%s'"
            " AND rolled_back IS NULL)" % run,
            "run %s does not exist or is already rolled back" % run)
        + """DO $fifo$
DECLARE newer text;
BEGIN
    SELECT o.name INTO newer
      FROM fifo_replay_run o
      JOIN fifo_replay_backup ob ON ob.run_name = o.name
      JOIN fifo_replay_backup b ON b.layer_id = ob.layer_id AND b.run_name = '%(run)s'
     WHERE o.rolled_back IS NULL
       AND o.seq > (SELECT seq FROM fifo_replay_run WHERE name = '%(run)s')
     ORDER BY o.seq DESC LIMIT 1;
    IF newer IS NULL THEN
        SELECT i.run_name INTO newer FROM fifo_replay_insert i
          JOIN fifo_replay_run o ON o.name = i.run_name
         WHERE i.month IN (SELECT b.row_data->'_insert'->>'month' FROM fifo_replay_backup b
                            WHERE b.run_name = '%(run)s' AND b.action = 'delete')
           AND o.seq > (SELECT seq FROM fifo_replay_run WHERE name = '%(run)s') LIMIT 1;
    END IF;
    IF newer IS NOT NULL THEN
        RAISE EXCEPTION 'roll back the newer run %% first', newer;
    END IF;
END $fifo$;
DO $fifo$
DECLARE changed text;
BEGIN
    SELECT string_agg(layer_id::text, ', ') INTO changed FROM (
        SELECT b.layer_id
          FROM fifo_replay_backup b
          JOIN fifo_replay_run u ON u.name = b.run_name
          LEFT JOIN stock_valuation_layer l ON l.id = b.layer_id
          LEFT JOIN LATERAL jsonb_populate_record(
                NULL::stock_valuation_layer, b.written) w ON true
         WHERE b.run_name = '%(run)s' AND b.action = 'update'
           AND (l.id IS NULL OR l.value IS DISTINCT FROM w.value
                OR l.unit_cost IS DISTINCT FROM w.unit_cost
                OR (u.kind = 'cutover' AND (%(queue_changed)s)))
         ORDER BY b.layer_id LIMIT 20) x;
    IF changed IS NOT NULL THEN
        RAISE EXCEPTION 'layers %% changed after run %(run)s wrote them; restore from the pg_dump', changed;
    END IF;
END $fifo$;
DELETE FROM stock_valuation_layer WHERE id IN (
    SELECT layer_id FROM fifo_replay_insert WHERE run_name = '%(run)s');
DELETE FROM fifo_replay_insert WHERE run_name = '%(run)s';
UPDATE stock_valuation_layer l SET %(restore)s
  FROM fifo_replay_backup b
  JOIN fifo_replay_run u ON u.name = b.run_name,
       LATERAL jsonb_populate_record(NULL::stock_valuation_layer, b.row_data) r
 WHERE b.run_name = '%(run)s' AND b.action = 'update' AND l.id = b.layer_id;
INSERT INTO stock_valuation_layer
SELECT r.* FROM fifo_replay_backup b,
       LATERAL jsonb_populate_record(NULL::stock_valuation_layer, b.row_data) r
 WHERE b.run_name = '%(run)s' AND b.action = 'delete';
INSERT INTO fifo_replay_insert (layer_id, run_name, month, product_id)
SELECT i.layer_id, i.run_name, i.month, i.product_id
  FROM fifo_replay_backup b,
       LATERAL jsonb_populate_record(NULL::fifo_replay_insert, b.row_data->'_insert') i
 WHERE b.run_name = '%(run)s' AND b.action = 'delete';
UPDATE fifo_replay_run SET rolled_back = now() AT TIME ZONE 'utc' WHERE name = '%(run)s';
DELETE FROM fifo_replay_orig o WHERE NOT EXISTS (
    SELECT 1 FROM fifo_replay_backup b JOIN fifo_replay_run r ON r.name = b.run_name
     WHERE b.layer_id = o.layer_id AND b.action = 'update' AND r.rolled_back IS NULL);
COMMIT;
""" % dict(run=run, restore=restore, queue_changed=queue_changed))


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
