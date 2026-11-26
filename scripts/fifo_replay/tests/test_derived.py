import unittest

from fifo_replay.engine import replay
from fifo_replay.tests.helpers import C, D, L, P
from fifo_replay.verify import check


def codes(result):
    return [i.code for i in result.issues]


class TestDerived(unittest.TestCase):
    def test_customer_return_uses_new_cost_of_delivery(self):
        r = replay([L(1, 4, 40, "04-01"), L(2, -4, -999, "04-02", move=20),
                    L(3, 1, 250, "04-09", kind="return_in", origin_move_id=20)])
        self.assertEqual(r.values[3], D("10.00"))

    def test_return_of_precutoff_delivery_keeps_value(self):
        r = replay([L(3, 1, 250, "04-09", kind="return_in", origin_move_id=777)])
        self.assertEqual(r.values[3], D("250.00"))
        self.assertEqual(codes(r), [])

    def test_return_dated_before_its_delivery_keeps_value(self):
        r = replay([L(1, 4, 40, "04-01"),
                    L(3, 1, 250, "04-02", kind="return_in", origin_move_id=20),
                    L(2, -4, 0, "04-05", move=20)])
        self.assertEqual(r.values[3], D("250.00"))
        self.assertEqual(codes(r), ["return_before_origin"])

    def test_return_waits_for_same_day_delivery(self):
        r = replay([L(1, 4, 40, "04-01"),
                    L(3, 1, 250, "04-02", kind="return_in", origin_move_id=20, hour=1),
                    L(2, -4, 0, "04-02", move=20, hour=2)])
        self.assertEqual((r.values[3], codes(r)), (D("10.00"), []))

    def test_return_that_supplies_its_own_origin_is_not_a_shortage(self):
        # production data (ST01/ADJ/0001): the receipt is entered as the return of
        # a move that is dated a minute later and issues exactly that stock
        layers = [L(8, -5, 0, "04-01", product=2, hour=0),
                  L(1, 195, 100, "04-01", kind="return_in", move=2000,
                    origin_move_id=1000, hour=1),
                  L(2, -195, 0, "04-01", move=1000, hour=2)]
        r = replay(layers)
        self.assertEqual(r.blocked, {2: "2026-04"})
        self.assertEqual((r.values[1], r.values[2]), (D("100.00"), D("-100.00")))
        self.assertEqual(r.queue, [])
        self.assertIn("return_before_origin", codes(r))

    def test_produce_adds_component_delta_and_keeps_overhead(self):
        r = replay([L(1, 2, 30, "04-01"), C(2, -2, -20, "04-02", product=1),
                    P(3, 1, 25, "04-02", product=2)])
        self.assertEqual(r.values[3], D("35.00"))  # 25 + (30 - 20)

    def test_two_outputs_split_delta_by_original_value(self):
        r = replay([L(1, 2, 30, "04-01"), C(2, -2, -20, "04-02", product=1),
                    P(3, 1, 15, "04-02", product=2), P(4, 1, 5, "04-02", product=3)])
        self.assertEqual((r.values[3], r.values[4]), (D("22.50"), D("7.50")))

    def test_rounding_remainder_goes_to_last_output(self):
        r = replay([L(1, 1, 40, "04-01"), C(2, -1, -30, "04-02", product=1),
                    P(3, 1, 10, "04-02", product=2), P(4, 1, 10, "04-02", product=3),
                    P(5, 1, 10, "04-02", product=4)])
        self.assertEqual([r.values[i] for i in (3, 4, 5)],
                         [D("13.33"), D("13.33"), D("13.34")])

    def test_zero_original_outputs_split_delta_by_quantity(self):
        r = replay([L(1, 1, 40, "04-01"), C(2, -1, -30, "04-02", product=1),
                    P(3, 3, 0, "04-02", product=2), P(4, 1, 0, "04-02", product=3)])
        self.assertEqual((r.values[3], r.values[4]), (D("7.50"), D("2.50")))

    def test_short_component_blocks_finished_good(self):
        r = replay([C(2, -2, -20, "04-02", product=1), P(3, 1, 25, "04-02", product=2)])
        self.assertEqual(r.blocked, {1: "2026-04", 2: "2026-04"})
        self.assertIn("blocked_component", codes(r))

    def test_shortage_is_blamed_on_component_not_waiting_finished_good(self):
        r = replay([L(9, -1, 0, "04-02", product=2, hour=1),
                    C(2, -2, -20, "04-02", product=1, hour=2),
                    P(3, 1, 25, "04-02", product=2, hour=3)])
        self.assertEqual([(i.code, i.product_id) for i in r.issues],
                         [("shortage", 1), ("blocked_component", 2)])

    def test_component_blocked_later_in_month_still_blocks_output(self):
        r = replay([L(1, 2, 30, "04-01"), C(2, -2, -20, "04-02", product=1),
                    P(3, 1, 25, "04-02", product=2), L(4, -5, 0, "04-20", product=1)])
        self.assertEqual(r.blocked, {1: "2026-04", 2: "2026-04"})
        self.assertNotIn(3, r.values)
        self.assertEqual(r.queue, [])

    def test_late_component_blocks_output(self):
        r = replay([L(1, 2, 30, "04-01"), P(3, 1, 25, "04-02", product=2),
                    C(2, -2, -20, "04-03", product=1)])
        self.assertEqual(r.blocked, {2: "2026-04"})
        self.assertIn("late_component", codes(r))

    def test_negative_output_cost_blocks(self):
        r = replay([L(1, 1, 1, "04-01"), C(2, -1, -100, "04-02", product=1),
                    P(3, 1, 20, "04-02", product=2)])
        self.assertEqual(r.blocked, {2: "2026-04"})
        self.assertIn("negative_cost", codes(r))

    def test_frozen_quantity_layer_blocks(self):
        r = replay([L(1, 1, 5, "04-01", frozen=True)])
        self.assertEqual((r.blocked, codes(r)), ({1: "2026-04"}, ["frozen_qty_layer"]))

    def test_component_quantity_correction_is_part_of_the_order_cost(self):
        layers = [L(1, 10, 100, "04-01"), C(2, -4, -48, "04-02", product=1, move=20),
                  L(3, 1, 12, "04-02", kind="return_in", move=20, origin_move_id=20,
                    mo_key="mo:1"),
                  P(4, 1, 60, "04-02", product=2)]
        r = replay(layers)
        self.assertEqual((r.values[2], r.values[3]), (D("-40.00"), D("10.00")))
        self.assertEqual(r.values[4], D("54.00"))  # 60 + (30 - 36)
        self.assertEqual(check(layers, r), [])


if __name__ == "__main__":
    unittest.main()
