import unittest
from datetime import datetime

from fifo_replay.engine import replay
from fifo_replay.tests.helpers import D, L


class TestQueue(unittest.TestCase):
    def test_out_consumes_oldest_document_date_first(self):
        r = replay([L(1, 10, 100, "04-02"), L(2, 10, 300, "04-01"), L(3, -12, -1, "04-03")])
        self.assertEqual(r.values[3], D("-320.00"))  # 10@30 + 2@10
        self.assertEqual(
            [(l.layer_id, l.qty, l.value) for l in r.queue], [(1, D(8), D("80.00"))])

    def test_many_small_outs_leave_no_residue(self):
        r = replay([L(1, 3, 10, "04-01")] + [L(i, -1, 0, "04-02") for i in (2, 3, 4)])
        self.assertEqual(sum(r.values[i] for i in (2, 3, 4)), D("-10.00"))
        self.assertEqual(r.queue, [])
        self.assertEqual(r.closing[("2026-04", 1, 1)], (D(0), D("0.00")))

    def test_warehouses_have_separate_queues(self):
        r = replay([L(1, 5, 50, "04-01", wh=1), L(2, 5, 500, "04-01", wh=2),
                    L(3, -5, 0, "04-02", wh=2)])
        self.assertEqual(r.values[3], D("-500.00"))

    def test_root_value_kept_and_until_excludes_later_layers(self):
        r = replay([L(1, 1, 7, "04-01"), L(2, 1, 9, "05-02")],
                   until=datetime(2026, 4, 30, 17))
        self.assertEqual(r.values, {1: D("7.00")})

    def test_layers_before_cutoff_rejected(self):
        with self.assertRaises(ValueError):
            replay([L(1, 1, 7, "03-01")])


if __name__ == "__main__":
    unittest.main()
