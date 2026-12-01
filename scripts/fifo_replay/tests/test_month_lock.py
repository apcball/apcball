"""Apply and rollback while the month lock of buz_valuation_lock is set."""
import importlib.util
import unittest
from pathlib import Path

from fifo_replay import db
from fifo_replay.tests.pg import docker_available, start_postgres, stop_postgres
from fifo_replay.tests import test_apply_sql as apply_tests

LOCK_SQL = Path(__file__).resolve().parents[3] / "buz_valuation_lock" / "sql.py"


def lock_script():
    spec = importlib.util.spec_from_file_location("vlock_sql", LOCK_SQL)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return (
        "CREATE TABLE ir_config_parameter (id serial, key text UNIQUE, value text);\n"
        + module.functions_sql() + module.layer_trigger_sql()
        + "INSERT INTO ir_config_parameter (key, value) VALUES ('%s', '2099-12-31');\n"
        % module.PARAM)


@unittest.skipUnless(LOCK_SQL.exists() and docker_available(),
                     "needs buz_valuation_lock and docker")
class TestWithMonthLock(apply_tests.TestApplySql):
    """Every apply, cutover and rollback test again, with every month locked."""

    def setUp(self):
        super().setUp()
        self.write(lock_script())

    def write(self, script):
        # the test's own edits of old rows pass the lock; the replay's scripts
        # (transactions of their own) have to pass it by themselves
        if not script.startswith("BEGIN"):
            script = "SET buz.valuation_lock_bypass = 'on';\n" + script
        return super().write(script)

    def test_a_write_that_does_not_ask_is_refused(self):
        with self.assertRaisesRegex(RuntimeError, "VALUATION_LOCK"):
            db.run_sql(self.target,
                       "UPDATE stock_valuation_layer SET value = 1 WHERE id = 6;",
                       readonly=False)
