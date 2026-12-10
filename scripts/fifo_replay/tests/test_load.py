import tempfile
import unittest
from datetime import datetime
from pathlib import Path
from unittest import mock

from fifo_replay import db, sql
from fifo_replay.load import classify, load_decisions, load_lc_lines, load_layers
from fifo_replay.tests.helpers import D
from fifo_replay.tests.pg import docker_available, start_postgres, stop_postgres


def row(qty, **kw):
    base = dict(
        qty=str(qty), lc_id="", account_move_id="", parent_qty="",
        src_usage="internal", dst_usage="customer", origin_returned_move_id="",
        production_id="", raw_material_production_id="", unbuild_id="")
    base.update(kw)
    return base


class TestClassify(unittest.TestCase):
    def test_classify(self):
        both = {-1, 1}
        cases = [
            ("landed cost", row(0, lc_id="9"), {1}, "lc"),
            ("value row with GL", row(0, account_move_id="5"), {1}, "price_diff"),
            ("value row without GL", row(0, parent_qty="3"), {1}, "manual_value"),
            ("negative parent", row(0, parent_qty="-3"), {-1}, "vacuum"),
            ("transfer in leg", row(2, dst_usage="internal"), both, "transfer"),
            ("transit leg", row(2, src_usage="transit", dst_usage="internal"),
             both, "transfer"),
            ("MO component", row(-1, dst_usage="production",
                                 raw_material_production_id="7"), {-1}, "consume"),
            ("MO finished", row(1, src_usage="production", dst_usage="internal",
                                production_id="7"), {1}, "produce"),
            ("unbuild consumed", row(-1, dst_usage="production", unbuild_id="3"),
             {-1}, "consume"),
            ("unbuild produced", row(1, src_usage="production", dst_usage="internal",
                                     unbuild_id="3"), {1}, "produce"),
            ("unbuild receipt taken back", row(-1, src_usage="production",
                                               dst_usage="internal", unbuild_id="3"),
             both, "unproduce"),
            ("customer return", row(1, src_usage="customer", dst_usage="internal",
                                    origin_returned_move_id="4"), {1}, "return_in"),
            ("vendor receipt", row(1, src_usage="supplier", dst_usage="internal"),
             {1}, "root"),
            ("supplier to transit", row(1, src_usage="supplier", dst_usage="transit"),
             {1}, "root"),
            ("delivery", row(-1), {-1}, "out"),
            ("return of a receipt", row(-1, src_usage="internal", dst_usage="supplier",
                                        origin_returned_move_id="4"), {-1}, "return_out"),
            ("delivery quantity corrected down", row(1), both, "return_in"),
        ]
        for name, data, signs, kind in cases:
            with self.subTest(name):
                self.assertEqual(classify(data, signs), kind)


HEADER = ("id,product_id,wh_id,qty,value,acc,created,move_id,parent_id,parent_qty,lc_id,"
          "account_move_id,locked,ref,src_usage,dst_usage,origin_returned_move_id,"
          "production_id,raw_material_production_id,unbuild_id\n")
ROWS = (
    "1,10,3,5,50.00,2026-04-01 03:00:00,2026-04-01 03:00:00.123456,100,,,,,,WH/IN/1,"
    "supplier,internal,,,,\n"
    "2,10,,0,-3.00,2026-04-02 03:00:00,2026-04-02 03:00:00,100,1,5,,55,f,\"BILL, x\","
    "supplier,internal,,,,\n"
    "3,10,3,-1,-10.00,2026-04-03 03:00:00,2026-04-03 03:00:00,101,,,,,t,MO/1,"
    "internal,production,,,8,\n"
    "4,10,3,1,10.00,2026-04-04 03:00:00,2026-04-04 03:00:00,102,,,,,f,UB/1,"
    "production,internal,,,,6\n"
    "5,10,3,1,10.00,2026-04-05 03:00:00,2026-04-05 03:00:00,103,,,,,f,DO/1,"
    "internal,customer,,,,\n"
    "6,10,3,-3,-30.00,2026-04-05 03:00:00,2026-04-05 03:00:00,103,,,,,f,DO/1,"
    "internal,customer,,,,\n")


def write(text):
    handle = tempfile.NamedTemporaryFile("w", suffix=".csv", delete=False, encoding="utf-8")
    with handle:
        handle.write(text)
    return Path(handle.name)


class TestLoad(unittest.TestCase):
    def test_load_layers_roundtrip(self):
        layers = {l.id: l for l in load_layers(write(HEADER + ROWS))}
        self.assertEqual(layers[1].qty, D("5"))
        self.assertEqual(layers[1].created, datetime(2026, 4, 1, 3, 0, 0, 123456))
        self.assertEqual((layers[1].kind, layers[1].frozen), ("root", False))
        self.assertEqual((layers[2].wh_id, layers[2].parent_id), (None, 1))
        self.assertEqual((layers[2].kind, layers[2].frozen, layers[2].ref),
                         ("price_diff", True, "BILL, x"))
        self.assertEqual((layers[3].kind, layers[3].mo_key, layers[3].frozen),
                         ("consume", "mo:8", True))
        self.assertEqual((layers[4].kind, layers[4].mo_key), ("produce", "ub:6"))
        # a correction on the delivery itself is priced like a return of it
        self.assertEqual((layers[5].kind, layers[5].origin_move_id), ("return_in", 103))
        self.assertEqual(layers[6].kind, "out")

    def test_a_one_sided_internal_move_is_refused(self):
        text = HEADER + ("7,10,3,1,10.00,2026-04-05 03:00:00,2026-04-05 03:00:00,104,,,,,f,"
                         "INT,internal,internal,,,,\n")
        with self.assertRaisesRegex(ValueError, "104"):
            load_layers(write(text))

    def test_load_lc_lines_and_decisions(self):
        self.assertEqual(load_lc_lines(write("cost_id,move_id,total\n9,1,12.5\n")),
                         {(9, 1): D("12.5")})
        # production holds adjustment lines whose amount is NULL
        self.assertEqual(load_lc_lines(write("cost_id,move_id,total\n276,310240,\n9,1,3\n")),
                         {(9, 1): D("3")})
        self.assertEqual(load_decisions(None), {})
        self.assertEqual(load_decisions(write("layer_id,decision\n3,zero\n")), {3: "zero"})
        with self.assertRaises(ValueError):
            load_decisions(write("layer_id,decision\n3,maybe\n"))


class TestSql(unittest.TestCase):
    def test_extract_uses_original_values_when_replay_tables_exist(self):
        plain = sql.extract_layers("2026-04-30 17:00:00", False)
        again = sql.extract_layers("2026-04-30 17:00:00", True)
        self.assertNotIn("fifo_replay", plain)
        self.assertIn("fifo_replay_orig", again)
        self.assertIn("fifo_replay_insert", again)

    def test_extract_rejects_a_malformed_end(self):
        with self.assertRaises(ValueError):
            sql.extract_layers("2026-04-30'; DROP TABLE x; --", False)


class TestDb(unittest.TestCase):
    def test_readonly_flag_is_inside_remote_command(self):
        done = mock.Mock(returncode=0, stdout="", stderr="")
        for target in ("prod", "uat", "test:x"):
            for readonly in (True, False):
                with mock.patch.object(db.subprocess, "run", return_value=done) as run:
                    db.run_sql(target, "SELECT 1;", readonly=readonly)
                argv = " ".join(run.call_args.args[0])
                self.assertEqual("default_transaction_read_only=on" in argv, readonly,
                                 (target, readonly))
                self.assertNotIn("env", run.call_args.kwargs)

    def test_backup_path_is_checked_on_the_server(self):
        found = mock.Mock(returncode=0)
        with mock.patch.object(db.subprocess, "run", return_value=found) as run:
            self.assertTrue(db.remote_file_exists("/home/x/svl.dump"))
        self.assertEqual(run.call_args.args[0][-1], "test -s /home/x/svl.dump")
        for path in ("svl.dump", "/a;rm -rf /", ""):
            with self.assertRaises(ValueError):
                db.remote_file_exists(path)

    def test_unknown_target_is_rejected(self):
        for target in ("live", "test:", "test:a;rm"):
            with self.assertRaises(ValueError):
                db.run_sql(target, "SELECT 1;")

    def test_psql_error_raises(self):
        failed = mock.Mock(returncode=3, stdout="", stderr="ERROR:  boom")
        with mock.patch.object(db.subprocess, "run", return_value=failed):
            with self.assertRaisesRegex(RuntimeError, "boom"):
                db.run_sql("prod", "SELECT 1;")


@unittest.skipUnless(docker_available(), "docker with postgres:16 is needed")
class TestDbContainer(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.name = start_postgres()

    @classmethod
    def tearDownClass(cls):
        stop_postgres(cls.name)

    def test_readonly_blocks_ddl(self):
        target = "test:%s" % self.name
        self.assertIn("on", db.run_sql(target, "SHOW default_transaction_read_only;"))
        with self.assertRaisesRegex(RuntimeError, "read-only transaction"):
            db.run_sql(target, "CREATE TABLE fifo_x(a int);")
        db.run_sql(target, "CREATE TABLE fifo_x(a int);", readonly=False)


if __name__ == "__main__":
    unittest.main()
