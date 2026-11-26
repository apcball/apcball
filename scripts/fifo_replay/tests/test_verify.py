import copy
import random
import unittest

from fifo_replay.engine import replay
from fifo_replay.tests.helpers import D, L, SCENARIO, SCENARIO_LC_LINES, T
from fifo_replay.verify import check, control_group


def codes(messages):
    return {m.split()[0] for m in messages}


class TestCheck(unittest.TestCase):
    def setUp(self):
        self.result = replay(SCENARIO, SCENARIO_LC_LINES)

    def broken(self, mutate):
        result = copy.deepcopy(self.result)
        mutate(result)
        return codes(check(SCENARIO, result))

    def test_clean_scenario_returns_empty(self):
        self.assertEqual(self.result.blocked, {})
        self.assertEqual(check(SCENARIO, self.result), [])

    def test_unplaced_value_is_not_a_violation(self):
        layers = [L(1, 10, 100, "04-01"), T(2, -10, "04-02", 1, 50),
                  T(3, 10, "04-02", 2, 50),
                  L(4, 0, -30, "04-03", kind="price_diff", move=1, parent_id=1,
                    frozen=True)]
        self.assertEqual(check(layers, replay(layers)), [])

    def test_consumed_price_diff_without_warehouse_is_not_a_violation(self):
        layers = [L(1, 10, 100, "04-01"),
                  L(3, 0, -30, "04-03", kind="price_diff", wh=None, move=1,
                    parent_id=1, frozen=True),
                  L(4, -10, -100, "05-02")]
        self.assertEqual(check(layers, replay(layers)), [])

    def test_detects_value_left_at_zero_quantity(self):
        layers = [L(1, 1, 10, "04-01"), L(2, -1, 0, "04-02")]
        result = replay(layers)
        result.closing[("2026-04", 1, 1)] = (D(0), D("3.00"))
        self.assertIn("G2", codes(check(layers, result)))

    def test_detects_negative_stock_value(self):
        key = ("2026-04", 1, 1)

        def mutate(r):
            r.closing[key] = (r.closing[key][0], D("-1.00"))
        self.assertIn("G2", self.broken(mutate))

    def test_detects_unbalanced_transfer_value(self):
        self.assertIn("G3T", self.broken(lambda r: r.values.update({3: D("1.00")})))

    def test_detects_manufacturing_delta_mismatch(self):
        self.assertIn("G3M", self.broken(lambda r: r.values.update({5: D("1.00")})))

    def test_detects_queue_quantity_mismatch(self):
        def mutate(r):
            r.queue[0].qty += 1
        self.assertIn("G6", self.broken(mutate))

    def test_detects_queue_value_mismatch(self):
        def mutate(r):
            r.queue[0].value += 1
        self.assertIn("G6", self.broken(mutate))

    def test_replay_is_deterministic_under_input_shuffle(self):
        for seed in range(20):
            shuffled = list(SCENARIO)
            random.Random(seed).shuffle(shuffled)
            self.assertEqual(replay(shuffled, SCENARIO_LC_LINES), self.result, seed)


class TestControlGroup(unittest.TestCase):
    CLEAN = [L(1, 10, 100, "04-01"), L(2, -4, -40, "04-02")]

    def test_clean_product_matches(self):
        self.assertEqual(control_group(self.CLEAN, replay(self.CLEAN)), (1, []))

    def test_wrong_stored_value_is_reported(self):
        layers = [self.CLEAN[0], L(2, -4, -41, "04-02")]
        count, mismatches = control_group(layers, replay(layers))
        self.assertEqual((count, len(mismatches)), (1, 1))
        self.assertIn("layer 2", mismatches[0])

    def test_backdated_product_is_not_counted(self):
        late = L(2, -4, -41, "04-02", created=self.CLEAN[0].acc.replace(day=20))
        layers = [self.CLEAN[0], late]
        self.assertEqual(control_group(layers, replay(layers)), (0, []))

    def test_product_entered_out_of_order_is_not_counted(self):
        # the issue carries an April date but was keyed after the later receipt:
        # old back-date tools rewrote create_date, only the id order shows it
        layers = [L(1, 10, 100, "04-01"), L(9, -4, -41, "04-02"),
                  L(5, 1, 10, "04-20")]
        self.assertEqual(control_group(layers, replay(layers)), (0, []))

    def test_other_kinds_two_warehouses_and_exclusions_are_not_counted(self):
        self.assertEqual(control_group(SCENARIO, replay(SCENARIO, SCENARIO_LC_LINES)), (0, []))
        two = [L(1, 1, 1, "04-01", wh=1), L(2, 1, 1, "04-01", wh=2)]
        self.assertEqual(control_group(two, replay(two)), (0, []))
        self.assertEqual(
            control_group(self.CLEAN, replay(self.CLEAN), exclude={1}), (0, []))


if __name__ == "__main__":
    unittest.main()
