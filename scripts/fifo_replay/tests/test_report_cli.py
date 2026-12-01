import json
import os
import tempfile
import unittest
from pathlib import Path
from unittest import mock

import openpyxl

from fifo_replay import cli, db
from fifo_replay.engine import replay
from fifo_replay.report import write_report
from fifo_replay.serialize import result_from_json, result_to_json
from fifo_replay.tests.helpers import D, L, LC, SCENARIO, SCENARIO_LC_LINES
from fifo_replay.tests.pg import docker_available, start_postgres, stop_postgres
from fifo_replay.tests.test_apply_sql import seed_script

NAMES = {"product": {1: "RAW", 2: "FG"}, "warehouse": {1: "RM01", 2: "PD01"}}
APRIL = [l for l in SCENARIO if l.id != 8]
CSV_HEADER = (
    "id,product_id,wh_id,qty,value,acc,created,move_id,parent_id,parent_qty,lc_id,"
    "account_move_id,locked,ref,src_usage,dst_usage,origin_returned_move_id,"
    "production_id,raw_material_production_id,unbuild_id\n")
ONE_RECEIPT = ("1,1,1,5,50,2026-04-01 03:00:00,2026-04-01 03:00:00,100,,,,,f,IN,"
               "supplier,internal,,,,\n")
ONE_SHORT_ISSUE = ("2,1,1,-9,-90,2026-04-02 03:00:00,2026-04-02 03:00:00,101,,,,,f,DO-9,"
                   "internal,customer,,,,\n")


def rows(sheet):
    return [list(row) for row in sheet.iter_rows(values_only=True)]


class TestReport(unittest.TestCase):
    def report(self, layers, lines=None, month="2026-04"):
        path = Path(tempfile.mkdtemp()) / "report.xlsx"
        write_report(path, month, layers, replay(layers, lines), NAMES)
        return openpyxl.load_workbook(path)

    def test_report_has_sheets_and_totals(self):
        result = replay(APRIL, SCENARIO_LC_LINES)
        book = self.report(APRIL, SCENARIO_LC_LINES)
        for name in ("สรุป", "RM01", "PD01", "ติดลบ", "ถูกหยุด", "ให้บัญชีตรวจ",
                     "รายการเปลี่ยน"):
            self.assertIn(name, book.sheetnames)
        summary = rows(book["สรุป"])
        self.assertEqual([r[0] for r in summary[1:]], ["RM01", "PD01", "รวม"])
        expected = sum(result.values[l.id] - l.value for l in APRIL if l.qty < 0)
        self.assertAlmostEqual(summary[-1][3], float(expected))
        closing = result.closing[("2026-04", 1, 1)][1] + result.closing[("2026-04", 1, 2)][1] \
            + result.closing[("2026-04", 2, 2)][1]
        self.assertAlmostEqual(summary[-1][5], float(closing))
        changed = {r[0] for r in rows(book["รายการเปลี่ยน"])[1:]}
        self.assertIn(7, changed)
        self.assertNotIn(1, changed)  # the receipt keeps its value

    def test_shortage_sheet_names_document_and_next_receipt(self):
        layers = [L(1, 1, 5, "04-01"), L(2, -3, 0, "04-02", ref="DO-9"),
                  L(3, 5, 25, "04-09", ref="IN-2"), L(4, 1, 1, "04-02", product=2)]
        book = self.report(layers)
        header, row = rows(book["ติดลบ"])[:2]
        self.assertEqual(row[:2], ["RAW", "RM01"])
        self.assertEqual((row[3], row[4], row[6]), ("DO-9", 2.0, "IN-2"))
        self.assertEqual(rows(book["ถูกหยุด"])[1][:2], ["RAW", "2026-04"])
        self.assertEqual(rows(book["สรุป"])[1][6], 1)

    def test_review_sheet_lists_returns_without_origin_and_issues(self):
        layers = [L(1, 1, 250, "04-02", src_usage="customer", ref="RET-1"),
                  L(2, 10, 100, "04-01"), L(3, -10, 0, "04-02", wh=1),
                  LC(4, 5, "04-03", move=2, parent_id=2)]
        book = self.report(layers, {(9, 2): D(5)})
        codes = {r[0] for r in rows(book["ให้บัญชีตรวจ"])[1:]}
        self.assertLessEqual({"customer_return_no_origin", "lc_consumed"}, codes)


class TestReportMonth(unittest.TestCase):
    def test_a_later_month_is_not_shown_as_april(self):
        layers = [L(1, 10, 100, "04-01"), LC(3, 20, "04-20", move=2, parent_id=2),
                  L(2, 10, 100, "05-02"), L(4, -99, 0, "05-03", product=1)]
        path = Path(tempfile.mkdtemp()) / "report.xlsx"
        write_report(path, "2026-04", layers, replay(layers, {(9, 2): D(30)}), NAMES)
        book = openpyxl.load_workbook(path)
        self.assertEqual(rows(book["ถูกหยุด"])[1:], [])  # blocked only from May
        self.assertEqual(rows(book["สรุป"])[-1][6], 0)
        self.assertEqual(rows(book["รายการเปลี่ยน"])[1:], [])
        self.assertAlmostEqual(rows(book["สรุป"])[-1][5], 120.0)


class TestSerialize(unittest.TestCase):
    def test_result_json_roundtrip(self):
        layers = SCENARIO + [
            L(20, 0, -3, "04-06", kind="price_diff", wh=None, move=1, parent_id=1,
              frozen=True),
            L(21, 0, 4, "04-06", kind="price_diff", parent_id=999),
            L(22, -1, 0, "05-03", product=9)]
        layers += [LC(23, 5, "04-07", move=24, parent_id=24), L(24, 1, 1, "05-04")]
        result = replay(layers, {**SCENARIO_LC_LINES, (9, 24): D(5)})
        self.assertTrue(result.deferred)
        self.assertTrue(result.inserts and result.nowh_value and result.unplaced
                        and result.issues and result.blocked and result.adjustments)
        self.assertEqual(result_from_json(result_to_json(result)), result)


class FakeDb:
    def __init__(self, layer_rows):
        self.layer_rows = layer_rows
        self.calls = []

    def __call__(self, target, script, *, readonly=True):
        self.calls.append((script, readonly))
        if "to_regclass" in script:
            return "f\n"
        if "md5(" in script:
            return "0" * 32 + "\n"
        if "AS parent_qty" in script:
            return CSV_HEADER + self.layer_rows
        if "stock_valuation_adjustment_lines a" in script:
            return "cost_id,move_id,total\n"
        if "AS kind" in script:
            return "kind,id,code\nproduct,1,RAW\nwarehouse,1,RM01\n"
        if "remaining_qty <> 0" in script:
            return ""
        raise AssertionError("unexpected SQL: %s" % script[:200])


class CliCase(unittest.TestCase):
    def setUp(self):
        self.out = Path(tempfile.mkdtemp())
        patcher = mock.patch.dict(os.environ, {"FIFO_REPLAY_OUT": str(self.out)})
        patcher.start()
        self.addCleanup(patcher.stop)
        for name in ("CONFIRM", "FREEZE_CONFIRMED", "ZERO_PRECUTOFF"):
            os.environ.pop(name, None)
        quiet = mock.patch("builtins.print")
        quiet.start()
        self.addCleanup(quiet.stop)

    def fake(self, layer_rows=ONE_RECEIPT):
        fake = FakeDb(layer_rows)
        patcher = mock.patch.object(db, "run_sql", fake)
        patcher.start()
        self.addCleanup(patcher.stop)
        return fake

    def meta(self, run):
        return json.loads((self.out / run / "meta.json").read_text())


class TestCli(CliCase):
    def test_dry_never_calls_writable_sql(self):
        fake = self.fake()
        self.assertEqual(cli.main(["dry", "2026-04", "--run", "r1"]), 0)
        self.assertTrue(fake.calls)
        self.assertTrue(all(readonly for _, readonly in fake.calls))
        for name in ("layers.csv", "lc_lines.csv", "result.json", "report.xlsx",
                     "meta.json"):
            self.assertTrue((self.out / "r1" / name).exists(), name)
        meta = self.meta("r1")
        self.assertEqual(
            (meta["month"], meta["target"], meta["until"], meta["usable"]),
            ("2026-04", "prod", "2026-04-30 17:00:00", True))

    def test_dry_counts_issues_and_will_not_reuse_a_folder(self):
        self.fake(ONE_RECEIPT + ONE_SHORT_ISSUE)
        self.assertEqual(cli.main(["dry", "2026-04", "--run", "r1"]), 0)
        self.assertEqual(self.meta("r1")["issues"], {"shortage": 1})
        self.assertNotEqual(cli.main(["dry", "2026-04", "--run", "r1"]), 0)

    def test_dry_with_violations_exits_nonzero_and_is_unusable(self):
        self.fake()
        with mock.patch.object(cli, "check", return_value=["G2 broken"]):
            self.assertEqual(cli.main(["dry", "2026-04", "--run", "r1"]), 1)
        self.assertFalse(self.meta("r1")["usable"])

    def test_apply_refuses_failed_dry_run(self):
        fake = self.fake()
        with mock.patch.object(cli, "check", return_value=["G2 broken"]):
            cli.main(["dry", "2026-04", "--run", "r1", "--target", "uat"])
        fake.calls.clear()
        self.assertNotEqual(cli.main(["apply", "r1", "--target", "uat"]), 0)
        self.assertEqual(fake.calls, [])

    def test_prod_apply_needs_confirm(self):
        fake = self.fake()
        cli.main(["dry", "2026-04", "--run", "r1"])
        fake.calls.clear()
        for command in (["apply", "r1", "--target", "prod"],
                        ["rollback", "r1", "--target", "prod"]):
            self.assertEqual(cli.main(command), 2)
        self.assertEqual(fake.calls, [])

    def test_apply_refuses_a_dry_run_of_another_database(self):
        fake = self.fake()
        cli.main(["dry", "2026-04", "--run", "r1", "--target", "uat"])
        fake.calls.clear()
        with mock.patch.dict(os.environ, {"CONFIRM": "APPLY-PROD"}):
            self.assertNotEqual(cli.main(["apply", "r1", "--target", "prod"]), 0)
        self.assertEqual(fake.calls, [])

    def test_cutover_needs_freeze_flag(self):
        fake = self.fake()
        self.assertEqual(cli.main(["cutover", "2026-04", "--target", "test:x"]), 2)
        self.assertEqual(fake.calls, [])

    def test_dry_replays_everything_but_fingerprints_the_month(self):
        fake = self.fake()
        cli.main(["dry", "2026-04", "--run", "r1"])
        extract = [s for s, _ in fake.calls if "AS parent_qty" in s]
        self.assertIn("9999-01-01", extract[0])
        for script, _ in fake.calls:
            if "md5(" in script:
                self.assertIn("2026-04-30 17:00:00", script)

    def test_writes_need_an_explicit_target(self):
        fake = self.fake()
        cli.main(["dry", "2026-04", "--run", "r1"])
        fake.calls.clear()
        with mock.patch.dict(os.environ, {"CONFIRM": "APPLY-PROD", "FREEZE_CONFIRMED": "1",
                                          "BACKUP_FILE": "/b.dump"}):
            for command in (["apply", "r1"], ["rollback", "r1"], ["cutover", "2026-04"]):
                self.assertEqual(cli.main(command), 2, command)
        self.assertEqual(fake.calls, [])

    def test_prod_apply_needs_a_backup_that_exists(self):
        fake = self.fake()
        cli.main(["dry", "2026-04", "--run", "r1"])
        fake.calls.clear()
        command = ["apply", "r1", "--target", "prod"]
        with mock.patch.dict(os.environ, {"CONFIRM": "APPLY-PROD"}):
            os.environ.pop("BACKUP_FILE", None)
            self.assertEqual(cli.main(command), 2)
            os.environ["BACKUP_FILE"] = "/home/x/svl.dump"
            with mock.patch.object(db, "remote_file_exists", return_value=False):
                self.assertEqual(cli.main(command), 2)
            self.assertEqual(fake.calls, [])
            with mock.patch.object(db, "remote_file_exists", return_value=True):
                self.assertEqual(cli.main(command), 0)
        self.assertEqual([readonly for _, readonly in fake.calls], [False])

    def test_cutover_is_closed_on_real_databases(self):
        fake = self.fake()
        env = {"CONFIRM": "APPLY-PROD", "FREEZE_CONFIRMED": "1", "BACKUP_FILE": "/b.dump"}
        with mock.patch.dict(os.environ, env):
            for target in ("prod", "uat"):
                self.assertEqual(
                    cli.main(["cutover", "2026-04", "--target", target]), 2, target)
        self.assertEqual(fake.calls, [])

    def test_bad_month_is_rejected(self):
        fake = self.fake()
        for month in ("2026-13", "2026-03", "april"):
            self.assertNotEqual(cli.main(["dry", month]), 0, month)
        self.assertEqual(fake.calls, [])


@unittest.skipUnless(docker_available(), "docker with postgres:16 is needed")
class TestCliAgainstPostgres(CliCase):
    @classmethod
    def setUpClass(cls):
        cls.name = start_postgres()
        cls.target = "test:%s" % cls.name

    @classmethod
    def tearDownClass(cls):
        stop_postgres(cls.name)

    def total(self):
        return db.run_sql(
            self.target, "COPY (SELECT sum(value), sum(remaining_value)"
            " FROM stock_valuation_layer) TO STDOUT;")

    def test_dry_apply_rollback_and_cutover(self):
        db.run_sql(self.target, seed_script(SCENARIO, SCENARIO_LC_LINES), readonly=False)
        before = self.total()
        t = ["--target", self.target]
        self.assertEqual(cli.main(["dry", "2026-04", "--run", "apr"] + t), 0)
        self.assertEqual(cli.main(["apply", "apr"] + t), 0)
        self.assertNotEqual(self.total(), before)
        self.assertEqual(cli.main(["rollback", "apr"] + t), 0)
        self.assertEqual(self.total(), before)
        self.assertNotEqual(cli.main(["rollback", "apr"] + t), 0)
        db.run_sql(self.target, "UPDATE stock_valuation_layer SET value = value + 1"
                   " WHERE id = 7;", readonly=False)
        self.assertEqual(cli.main(["apply", "apr"] + t), 2)  # stale dry run
        db.run_sql(self.target, "UPDATE stock_valuation_layer SET value = value - 1"
                   " WHERE id = 7;", readonly=False)
        self.assertEqual(cli.main(["dry", "2026-04", "--run", "apr2"] + t), 0)
        self.assertEqual(cli.main(["apply", "apr2"] + t), 0)
        db.run_sql(self.target, "UPDATE stock_valuation_layer SET value = 777"
                   " WHERE id = 7;", readonly=False)
        self.assertEqual(cli.main(["dry", "2026-04", "--run", "apr3"] + t), 1)
        self.assertIn("DRIFT layer 7", " ".join(self.meta("apr3")["violations"]))
        db.run_sql(self.target, "UPDATE stock_valuation_layer SET value = 8"
                   " WHERE id = 7;", readonly=False)
        self.assertEqual(cli.main(["rollback", "apr2"] + t), 0)
        with mock.patch.dict(os.environ, {"FREEZE_CONFIRMED": "1"}):
            self.assertEqual(cli.main(["cutover", "2026-04", "--run", "cut"] + t), 0)
        value, remaining = self.total().split()
        self.assertEqual(float(value), float(remaining))
        self.assertEqual(cli.main(["check"] + t) in (0, 1), True)


if __name__ == "__main__":
    unittest.main()
