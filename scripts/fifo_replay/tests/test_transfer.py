import unittest

from fifo_replay.engine import replay
from fifo_replay.tests.helpers import D, L, T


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

    def test_unequal_quantities_block_product(self):
        r = replay([L(1, 10, 100, "04-01"), T(2, -4, "04-02", 1, 50),
                    T(3, 3, "04-02", 2, 50)])
        self.assertEqual(r.blocked, {1: "2026-04"})
        self.assertEqual(r.issues[0].code, "unbalanced_move")
        self.assertNotIn(2, r.values)


if __name__ == "__main__":
    unittest.main()
