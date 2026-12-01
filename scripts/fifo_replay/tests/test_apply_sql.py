"""Apply, cutover and rollback against a real (throwaway) PostgreSQL."""
import tempfile
import unittest
from dataclasses import replace
from decimal import Decimal
from pathlib import Path

from fifo_replay import db, sql
from fifo_replay.engine import replay
from fifo_replay.load import load_layers, load_lc_lines
from fifo_replay.model import Issue, apply_month
from fifo_replay.tests.helpers import D, L, LC, SCENARIO, SCENARIO_LC_LINES
from fifo_replay.tests.pg import docker_available, start_postgres, stop_postgres

APRIL_END = "2026-04-30 17:00:00"
MAY_END = "2026-05-31 17:00:00"
FOREVER = "9999-01-01 00:00:00"

SCHEMA = """
DROP SCHEMA public CASCADE; CREATE SCHEMA public;
CREATE TABLE stock_valuation_layer (
    id serial PRIMARY KEY, company_id int, product_id int, categ_id int,
    stock_valuation_layer_id int, stock_move_id int, account_move_id int,
    account_move_line_id int, create_date timestamp, write_date timestamp,
    description text, quantity numeric, unit_cost numeric, value numeric,
    remaining_qty numeric, remaining_value numeric, stock_landed_cost_id int,
    location_id int, warehouse_id int, locked boolean, origin_valuation_layer_id int,
    origin_remaining_qty numeric, origin_remaining_value numeric,
    accounting_date timestamp);
CREATE TABLE stock_move (
    id int PRIMARY KEY, reference text, location_id int, location_dest_id int,
    origin_returned_move_id int, production_id int, raw_material_production_id int,
    unbuild_id int, state text);
CREATE TABLE stock_location (id int PRIMARY KEY, usage text, warehouse_id int);
CREATE TABLE stock_warehouse (id int PRIMARY KEY, lot_stock_id int, code text);
CREATE TABLE stock_landed_cost (id int PRIMARY KEY, state text);
CREATE TABLE product_product (id int PRIMARY KEY, default_code text);
INSERT INTO product_product VALUES (1, 'RAW'), (2, 'FG');
CREATE TABLE stock_valuation_adjustment_lines (
    cost_id int, move_id int, additional_landed_cost numeric);
INSERT INTO stock_location VALUES
    (1, 'supplier', NULL), (2, 'internal', 1), (3, 'production', NULL),
    (4, 'customer', NULL), (5, 'internal', 2);
INSERT INTO stock_warehouse VALUES (1, 2, 'WH1'), (2, 5, 'WH2');
INSERT INTO stock_landed_cost VALUES (9, 'done');
"""

# kind -> (source location, destination location, MO column)
USAGE = {"root": (1, 2, None), "transfer": (2, 5, None), "out": (5, 4, None),
         "consume": (5, 3, "raw_material_production_id"),
         "produce": (3, 5, "production_id")}


def _v(value):
    if value is None:
        return "NULL"
    return "'%s'" % value


def seed_script(layers, lc_lines):
    rows, moves = [SCHEMA], set()
    for layer in layers:
        if layer.qty and layer.move_id not in moves:
            moves.add(layer.move_id)
            source, dest, column = USAGE[layer.kind]
            rows.append(
                "INSERT INTO stock_move (id, reference, location_id, location_dest_id,"
                " state%s) VALUES (%s, 'M%s', %s, %s, 'done'%s);" % (
                    ", " + column if column else "", layer.move_id, layer.move_id,
                    source, dest, ", 1" if column else ""))
        rows.append(
            "INSERT INTO stock_valuation_layer VALUES (%s, 1, %s, 1, %s, %s, NULL, NULL,"
            " %s, %s, 'seed', %s, 7, %s, 5, 5, %s, %s, %s, false, NULL, 3, 3, %s);" % (
                layer.id, layer.product_id, _v(layer.parent_id), _v(layer.move_id),
                _v(layer.created), _v(layer.created), layer.qty, layer.value,
                _v(layer.lc_id), 2 if layer.wh_id == 1 else 5, _v(layer.wh_id),
                _v(layer.acc)))
    rows.extend(
        "INSERT INTO stock_valuation_adjustment_lines VALUES (%s, %s, %s);" % (c, m, t)
        for (c, m), t in lc_lines.items())
    rows.append("SELECT setval('stock_valuation_layer_id_seq', 100);")
    return "\n".join(rows)


class TestGuards(unittest.TestCase):
    def setUp(self):
        self.result = replay(SCENARIO, SCENARIO_LC_LINES)

    def test_run_name_is_validated(self):
        for name in ("a b", "x';--", ""):
            with self.assertRaises(ValueError):
                sql.apply_sql(name, "2026-04", self.result, SCENARIO, "f" * 32, APRIL_END)
            with self.assertRaises(ValueError):
                sql.rollback_sql(name)

    def test_apply_refuses_undecided_manual_rows_of_the_month(self):
        self.result.issues.append(Issue("manual_undecided", 1, "2026-04", 7))
        with self.assertRaisesRegex(ValueError, "manual"):
            sql.apply_sql("r1", "2026-04", self.result, SCENARIO, "f" * 32, APRIL_END)
        sql.apply_sql("r1", "2026-05", self.result, SCENARIO, "f" * 32, FOREVER)
        with self.assertRaisesRegex(ValueError, "manual"):
            sql.cutover_sql("c1", "2026-04", self.result, SCENARIO, "f" * 32, FOREVER)

    def test_frozen_layers_are_never_value_targets(self):
        layers = [replace(l, frozen=True) if l.id == 7 else l for l in SCENARIO]
        script = sql.apply_sql("r1", "2026-04", self.result, layers, "f" * 32, APRIL_END)
        block = script.split("COPY fifo_value")[1].split("\\.")[0]
        ids = {line.split("\t")[0] for line in block.splitlines()[1:] if line}
        self.assertNotIn("7", ids)
        self.assertIn("1", ids)


@unittest.skipUnless(docker_available(), "docker with postgres:16 is needed")
class TestApplySql(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.name = start_postgres()
        cls.target = "test:%s" % cls.name

    @classmethod
    def tearDownClass(cls):
        stop_postgres(cls.name)

    def setUp(self):
        self.write(seed_script(SCENARIO, SCENARIO_LC_LINES))

    # -- helpers ----------------------------------------------------------

    def write(self, script):
        return db.run_sql(self.target, script, readonly=False)

    def scalar(self, query):
        out = db.run_sql(self.target, "COPY (%s) TO STDOUT;" % query)
        return out.strip()

    def number(self, query):
        return Decimal(self.scalar(query))

    def csv(self, script):
        path = Path(tempfile.mkdtemp()) / "out.csv"
        path.write_text(db.run_sql(self.target, script), encoding="utf-8")
        return path

    def dry(self, end=APRIL_END):
        tables = self.scalar("SELECT to_regclass('fifo_replay_orig') IS NOT NULL") == "t"
        # the replay always reads everything; ``end`` bounds the fingerprint only
        layers = load_layers(self.csv(sql.extract_layers(FOREVER, tables)))
        lines = load_lc_lines(self.csv(sql.extract_lc_lines()))
        return layers, replay(layers, lines), self.scalar(sql.fingerprint_sql(end))

    def apply(self, run, month="2026-04", end=APRIL_END):
        layers, result, fingerprint = self.dry(end)
        self.write(sql.apply_sql(run, month, result, layers, fingerprint, end))
        return layers, result

    def snapshot(self):
        return db.run_sql(
            self.target,
            "COPY (SELECT id, warehouse_id, quantity, unit_cost, value, remaining_qty,"
            " remaining_value, origin_remaining_qty, origin_remaining_value,"
            " origin_valuation_layer_id FROM stock_valuation_layer ORDER BY id)"
            " TO STDOUT;")

    def value(self, layer_id):
        return self.number(
            "SELECT value FROM stock_valuation_layer WHERE id = %s" % layer_id)

    # -- tests ------------------------------------------------------------

    def test_extraction_reproduces_the_scenario(self):
        layers, result, _ = self.dry(FOREVER)
        self.assertEqual({l.id: l.kind for l in layers}, {l.id: l.kind for l in SCENARIO})
        self.assertEqual(result.values, replay(SCENARIO, SCENARIO_LC_LINES).values)

    def test_apply_writes_only_target_month(self):
        _, result = self.apply("r1")
        self.assertEqual(self.value(7), D("8"))
        self.assertEqual(self.value(8), D("-10"))  # May untouched
        self.assertEqual(self.number(
            "SELECT unit_cost FROM stock_valuation_layer WHERE id = 6"),
            abs(result.values[6]))
        self.assertEqual(self.number(
            "SELECT value FROM stock_valuation_layer WHERE id > 100"), D("4"))
        self.assertEqual(self.scalar(
            "SELECT warehouse_id || ' ' || location_id || ' ' || quantity::int || ' '"
            " || stock_landed_cost_id FROM stock_valuation_layer WHERE id > 100"),
            "2 5 0 9")
        # the queue is left for the cutover
        self.assertEqual(self.number(
            "SELECT sum(remaining_qty) FROM stock_valuation_layer WHERE id <= 8"), D(40))

    def test_stale_fingerprint_aborts(self):
        layers, result, fingerprint = self.dry()
        self.write(
            "INSERT INTO stock_valuation_layer (product_id, warehouse_id, quantity, value,"
            " create_date, accounting_date) VALUES (1, 1, 1, 1, now(), '2026-04-10');")
        before = self.snapshot()
        with self.assertRaisesRegex(RuntimeError, "changed since the dry run"):
            self.write(sql.apply_sql(
                "r1", "2026-04", result, layers, fingerprint, APRIL_END))
        self.assertEqual(self.snapshot(), before)

    def test_live_queue_writes_do_not_change_fingerprint(self):
        before = self.scalar(sql.fingerprint_sql(APRIL_END))
        self.write("UPDATE stock_valuation_layer SET remaining_qty = 0,"
                   " remaining_value = 0, origin_remaining_qty = 1, write_date = now();")
        self.assertEqual(self.scalar(sql.fingerprint_sql(APRIL_END)), before)
        self.write("UPDATE stock_valuation_layer SET value = value + 1 WHERE id = 2;")
        self.assertNotEqual(self.scalar(sql.fingerprint_sql(APRIL_END)), before)

    def test_rerun_after_apply_is_idempotent(self):
        _, first = self.apply("r1")
        _, second = self.apply("r2")
        self.assertEqual(second.values, first.values)
        self.assertEqual([i.value for i in second.inserts], [i.value for i in first.inserts])
        self.assertEqual(self.scalar(
            "SELECT count(*) FROM stock_valuation_layer WHERE id > 100"), "1")
        self.assertEqual(self.scalar("SELECT count(*) FROM fifo_replay_insert"), "1")
        self.assertEqual(self.number(
            "SELECT value FROM fifo_replay_orig WHERE layer_id = 7"), D("20"))

    def test_reused_run_name_aborts(self):
        self.apply("r1")
        with self.assertRaisesRegex(RuntimeError, "already used"):
            self.apply("r1")

    def test_rollback_restores_every_column_and_removes_inserts(self):
        before = self.snapshot()
        self.apply("r1")
        self.write(sql.rollback_sql("r1"))
        self.assertEqual(self.snapshot(), before)
        self.assertEqual(self.scalar("SELECT count(*) FROM fifo_replay_orig"), "0")
        self.assertEqual(self.scalar("SELECT count(*) FROM fifo_replay_insert"), "0")
        with self.assertRaisesRegex(RuntimeError, "rolled back"):
            self.write(sql.rollback_sql("r1"))

    def test_rollback_goes_newest_first(self):
        before = self.snapshot()
        self.apply("r1")
        after_first = self.snapshot()
        self.apply("r2")
        with self.assertRaisesRegex(RuntimeError, "r2"):
            self.write(sql.rollback_sql("r1"))
        self.write(sql.rollback_sql("r2"))
        # same values; the re-created landed cost row has its first id again
        self.assertEqual(self.snapshot(), after_first)
        self.write(sql.rollback_sql("r1"))
        self.assertEqual(self.snapshot(), before)

    def test_frozen_row_aborts(self):
        layers, result, fingerprint = self.dry()
        self.write("UPDATE stock_valuation_layer SET locked = true WHERE id = 2;")
        before = self.snapshot()
        with self.assertRaisesRegex(RuntimeError, "locked or has a journal entry"):
            self.write(sql.apply_sql(
                "r1", "2026-04", result, layers, fingerprint, APRIL_END))
        self.assertEqual(self.snapshot(), before)

    def test_cutover_queue_matches_book(self):
        before = self.snapshot()
        layers, result, fingerprint = self.dry(FOREVER)
        self.write(sql.cutover_sql(
            "c1", "2026-04", result, layers, fingerprint, FOREVER))
        for column, book in (("remaining_value", "value"), ("remaining_qty", "quantity")):
            self.assertEqual(
                self.number("SELECT sum(%s) FROM stock_valuation_layer" % column),
                self.number("SELECT sum(%s) FROM stock_valuation_layer" % book))
        self.assertEqual(
            self.number("SELECT sum(origin_remaining_value) FROM stock_valuation_layer"),
            sum(lot.value for lot in result.queue))
        for lot in result.queue:
            link = self.scalar(
                "SELECT COALESCE(origin_valuation_layer_id, 0) FROM stock_valuation_layer"
                " WHERE id = %s" % lot.layer_id)
            self.assertEqual(int(link), 0 if lot.root_id == lot.layer_id else lot.root_id)
        self.write(sql.rollback_sql("c1"))
        self.assertEqual(self.snapshot(), before)

    def test_cutover_refuses_when_an_earlier_month_was_never_applied(self):
        layers, result, fingerprint = self.dry(FOREVER)
        before = self.snapshot()
        with self.assertRaisesRegex(RuntimeError, "earlier month"):
            self.write(sql.cutover_sql(
                "c1", "2026-05", result, layers, fingerprint, FOREVER))
        self.assertEqual(self.snapshot(), before)

    def test_cutover_after_april_apply_closes_the_books(self):
        self.apply("r1")
        layers, result, fingerprint = self.dry(FOREVER)
        self.write(sql.cutover_sql(
            "c1", "2026-05", result, layers, fingerprint, FOREVER))
        self.assertEqual(
            self.number("SELECT sum(remaining_value) FROM stock_valuation_layer"),
            self.number("SELECT sum(value) FROM stock_valuation_layer"))

    def test_cutover_refuses_when_an_earlier_landed_cost_share_is_missing(self):
        self.apply("r1")
        self.write("DELETE FROM stock_valuation_layer WHERE id > 100;")
        layers, result, fingerprint = self.dry(FOREVER)
        with self.assertRaisesRegex(RuntimeError, "earlier month"):
            self.write(sql.cutover_sql(
                "c1", "2026-05", result, layers, fingerprint, FOREVER))

    def test_apply_rollback_leaves_the_live_queue_alone(self):
        self.apply("r1")
        self.write("UPDATE stock_valuation_layer SET remaining_qty = 0,"
                   " remaining_value = 0 WHERE id = 1;")  # a live delivery
        self.write(sql.rollback_sql("r1"))
        self.assertEqual(self.number(
            "SELECT remaining_qty FROM stock_valuation_layer WHERE id = 1"), D(0))
        self.assertEqual(self.value(7), D(20))

    def test_rollback_refuses_after_a_value_was_edited(self):
        self.apply("r1")
        self.write("UPDATE stock_valuation_layer SET value = 123 WHERE id = 7;")
        before = self.snapshot()
        with self.assertRaisesRegex(RuntimeError, "changed after"):
            self.write(sql.rollback_sql("r1"))
        self.assertEqual(self.snapshot(), before)

    def test_cutover_rollback_refuses_after_live_consumption(self):
        layers, result, fingerprint = self.dry(FOREVER)
        self.write(sql.cutover_sql(
            "c1", "2026-04", result, layers, fingerprint, FOREVER))
        self.write("UPDATE stock_valuation_layer SET remaining_qty = remaining_qty - 1"
                   " WHERE id = 1;")
        with self.assertRaisesRegex(RuntimeError, "changed after"):
            self.write(sql.rollback_sql("c1"))

    def test_later_edit_of_a_replayed_value_is_reported_as_drift(self):
        self.apply("r1")
        self.assertEqual(self.scalar(sql.drift_query()), "")
        self.write("UPDATE stock_valuation_layer SET value = 120 WHERE id = 7;")
        self.assertEqual(self.scalar(sql.drift_query()), "7")
        self.write("UPDATE stock_valuation_layer SET value = 20 WHERE id = 7;")
        self.assertEqual(self.scalar(sql.drift_query()), "")  # back to the original

    def test_product_blocked_after_apply_gets_its_original_values_back(self):
        original = self.snapshot()
        self.apply("r1")
        applied = self.snapshot()
        self.write(  # a back-dated April issue makes product 1 short
            "INSERT INTO stock_move (id, reference, location_id, location_dest_id, state)"
            " VALUES (500, 'LATE', 2, 4, 'done');"
            "INSERT INTO stock_valuation_layer (id, company_id, product_id, quantity,"
            " value, stock_move_id, warehouse_id, create_date, accounting_date)"
            " VALUES (90, 1, 1, -99, -1, 500, 1, '2026-04-01 04:00', '2026-04-01 04:00');")
        layers, result, fingerprint = self.dry()
        self.assertEqual(set(result.blocked), {1, 2})
        out = self.write(sql.apply_sql(
            "r2", "2026-04", result, layers, fingerprint, APRIL_END))
        self.assertIn("restored", out)
        self.assertEqual(self.value(7), D(20))
        self.assertEqual(self.scalar(
            "SELECT count(*) FROM stock_valuation_layer WHERE id > 100"), "0")
        self.assertEqual(self.scalar(sql.drift_query()), "")
        with self.assertRaisesRegex(RuntimeError, "r2"):
            self.write(sql.rollback_sql("r1"))
        self.write("DELETE FROM stock_valuation_layer WHERE id = 90;")
        self.write(sql.rollback_sql("r2"))
        self.assertEqual(self.snapshot(), applied)
        self.write(sql.rollback_sql("r1"))
        self.assertEqual(self.snapshot(), original)

    def test_a_month_cannot_be_applied_before_the_earlier_ones(self):
        before = self.snapshot()
        layers, result, fingerprint = self.dry(FOREVER)
        with self.assertRaisesRegex(RuntimeError, "earlier month"):
            self.write(sql.apply_sql(
                "r1", "2026-05", result, layers, fingerprint, FOREVER))
        self.assertEqual(self.snapshot(), before)

    def test_landed_cost_before_a_next_month_receipt_survives_month_by_month(self):
        scenario = [L(1, 10, 100, "05-02"), LC(3, 20, "04-25")]
        self.write(seed_script(scenario, {(9, 1): D(30)}))
        layers, result = self.apply("apr", "2026-04", APRIL_END)
        self.assertEqual(apply_month(result, [l for l in layers if l.id == 3][0]),
                         "2026-05")
        self.assertEqual(self.value(3), D(20))  # not April's to write
        self.apply("may", "2026-05", MAY_END)
        self.assertEqual(self.value(3), D(30))
        layers, result, fingerprint = self.dry(FOREVER)
        self.write(sql.cutover_sql(
            "c1", "2026-06", result, layers, fingerprint, FOREVER))

    def test_cutover_leaves_blocked_products_queue_alone(self):
        layers, result, fingerprint = self.dry(FOREVER)
        result.blocked = {2: "2026-05"}
        self.write(sql.cutover_sql(
            "c1", "2026-04", result, layers, fingerprint, FOREVER))
        self.assertEqual(self.number(
            "SELECT sum(remaining_qty) FROM stock_valuation_layer WHERE product_id = 2"),
            D(10))

    def test_cutover_zeroes_precutoff_queue_only_when_asked(self):
        old = ("SELECT remaining_qty FROM stock_valuation_layer WHERE id = 90")
        self.write(
            "INSERT INTO stock_valuation_layer (id, product_id, warehouse_id, quantity,"
            " value, remaining_qty, remaining_value, create_date) VALUES"
            " (90, 1, 1, 2, 2, 2, 2, '2026-03-01');")
        layers, result, fingerprint = self.dry(FOREVER)
        self.write(sql.cutover_sql(
            "c1", "2026-04", result, layers, fingerprint, FOREVER))
        self.assertEqual(self.number(old), D(2))
        layers, result, fingerprint = self.dry(FOREVER)
        self.write(sql.cutover_sql(
            "c2", "2026-04", result, layers, fingerprint, FOREVER, zero_precutoff=True))
        self.assertEqual(self.number(old), D(0))


if __name__ == "__main__":
    unittest.main()
