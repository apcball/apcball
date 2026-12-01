import unittest

from fifo_replay.engine import replay
from fifo_replay.model import apply_month
from fifo_replay.tests.helpers import D, L, T
from fifo_replay.verify import check


class TestTransfer(unittest.TestCase):
    def test_in_leg_equals_out_leg(self):
        r = replay([L(1, 10, 100, "04-01"), T(2, -4, "04-02", 1, 50), T(3, 4, "04-02", 2, 50)])
        self.assertEqual((r.values[2], r.values[3]), (D("-40.00"), D("40.00")))

    def test_split_in_layers_follow_lot_order_and_root(self):
        r = replay([L(1, 2, 20, "04-01"), L(2, 2, 100, "04-02"),
                    T(3, -4, "04-03", 1, 50), T(4, 2, "04-03", 2, 50),
                    T(5, 2, "04-03", 2, 50)])
        self.assertEqual((r.values[4], r.values[5]), (D("20.00"), D("100.00")))
        self.assertEqual({l.layer_id: l.root_id for l in r.queue}, {4: 1, 5: 2})
        self.assertIn(50, r.queue[0].lineage)

    def test_move_inside_one_warehouse_without_stock_is_not_a_shortage(self):
        # production data (FG30/INT/26/04/00138): both legs in the same warehouse
        # while it holds none of the product; its stock does not go negative
        layers = [T(1, 1, "04-02", 8, 50), T(2, -1, "04-02", 8, 50)]
        r = replay(layers)
        self.assertEqual(r.blocked, {})
        self.assertEqual((r.values[1], r.values[2]), (D("999.00"), D("-999.00")))
        self.assertEqual(r.queue, [])
        self.assertEqual([i.code for i in r.issues], ["transfer_without_stock"])
        self.assertEqual(check(layers, r), [])

    def test_move_inside_one_warehouse_waits_for_same_day_stock(self):
        r = replay([T(1, 1, "04-02", 1, 50, hour=1), T(2, -1, "04-02", 1, 50, hour=1),
                    L(3, 1, 5, "04-02", hour=2)])
        self.assertEqual((r.values[2], r.issues), (D("-5.00"), []))

    def test_same_day_transfer_and_its_return_without_stock_cancel_out(self):
        # production data (RM02/TFPD21/26/04/00001 and its return)
        layers = [T(1, -1, "04-05", 1, 50), T(2, 1, "04-05", 2, 50),
                  T(3, -1, "04-05", 2, 60), T(4, 1, "04-05", 1, 60)]
        r = replay(layers)
        self.assertEqual((r.blocked, r.queue), ({}, []))
        self.assertEqual([r.values[i] for i in (1, 2, 3, 4)],
                         [D("-999.00"), D("999.00"), D("-999.00"), D("999.00")])
        self.assertEqual({i.code for i in r.issues}, {"transfer_without_stock"})
        self.assertEqual(check(layers, r), [])

    def test_one_way_transfer_without_stock_is_still_a_shortage(self):
        r = replay([T(1, -1, "04-05", 1, 50), T(2, 1, "04-05", 2, 50)])
        self.assertEqual(r.blocked, {1: "2026-04"})
        self.assertEqual([i.code for i in r.issues], ["shortage"])

    def test_legs_either_side_of_a_month_end_are_applied_in_the_later_month(self):
        layers = [L(1, 10, 100, "04-01"),
                  T(2, 4, "04-30", 2, 50, hour=16), T(3, -4, "04-30", 1, 50, hour=18)]
        r = replay(layers)
        self.assertEqual([apply_month(r, l) for l in layers],
                         ["2026-04", "2026-05", "2026-05"])

    def test_unequal_quantities_block_product(self):
        r = replay([L(1, 10, 100, "04-01"), T(2, -4, "04-02", 1, 50),
                    T(3, 3, "04-02", 2, 50)])
        self.assertEqual(r.blocked, {1: "2026-04"})
        self.assertEqual(r.issues[0].code, "unbalanced_move")
        self.assertNotIn(2, r.values)


if __name__ == "__main__":
    unittest.main()
