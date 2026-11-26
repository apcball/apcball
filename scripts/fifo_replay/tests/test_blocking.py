import unittest
from dataclasses import replace
from datetime import datetime

from fifo_replay.engine import replay
from fifo_replay.model import month_of
from fifo_replay.tests.helpers import D, L, T


class TestBlocking(unittest.TestCase):
    def test_same_day_receipt_after_issue_is_not_a_shortage(self):
        r = replay([L(1, -2, 0, "04-05", hour=1), L(2, 2, 20, "04-05", hour=9)])
        self.assertEqual((r.blocked, r.values[1]), ({}, D("-20.00")))

    def test_same_day_chain_of_transfers_resolves_in_dependency_order(self):
        r = replay([T(3, -1, "04-05", 2, 61, hour=1), T(4, 1, "04-05", 3, 61, hour=1),
                    T(1, -1, "04-05", 1, 60, hour=2), T(2, 1, "04-05", 2, 60, hour=2),
                    L(5, 1, 8, "04-05", hour=13)])
        self.assertEqual((r.blocked, r.values[4]), ({}, D("8.00")))

    def test_bangkok_midnight_splits_days_and_months(self):
        issue = replace(L(1, -1, 0, "04-30"), acc=datetime(2026, 4, 30, 16, 59, 59))
        receipt = replace(L(2, 1, 5, "04-30"), acc=datetime(2026, 4, 30, 17, 0, 0))
        r = replay([issue, receipt])
        self.assertEqual(r.blocked, {1: "2026-04"})
        self.assertEqual(month_of(receipt.acc), "2026-05")
        self.assertEqual(month_of(datetime(2026, 3, 31, 2)), "2026-04")

    def test_blocked_from_month_keeps_earlier_months(self):
        r = replay([L(1, 5, 50, "04-01"), L(2, -1, 0, "04-02"), L(3, -9, 0, "05-02"),
                    L(4, 1, 1, "06-01")])
        self.assertEqual(r.blocked, {1: "2026-05"})
        self.assertEqual(set(r.values), {1, 2})
        self.assertEqual(r.queue, [])
        self.assertEqual([k[0] for k in r.closing], ["2026-04"])

    def test_other_products_unaffected(self):
        r = replay([L(1, -1, 0, "04-02", product=1), L(2, 1, 3, "04-02", product=2)])
        self.assertEqual(set(r.values), {2})

    def test_shortage_issue_names_need_and_available(self):
        r = replay([L(1, 1, 5, "04-01"), L(2, -3, 0, "04-02", ref="DO-9")])
        self.assertEqual([(i.code, i.layer_id) for i in r.issues], [("shortage", 2)])
        for text in ("need 3", "available 1", "DO-9"):
            self.assertIn(text, r.issues[0].detail)

    def test_same_day_lots_consumed_in_document_time_order(self):
        # the later-dated receipt becomes ready first only because the earlier
        # one is a transfer waiting for its source
        r = replay([T(1, -1, "04-05", 2, 60, hour=1), T(2, 1, "04-05", 1, 60, hour=1),
                    L(3, 1, 90, "04-05", wh=1, hour=2), L(4, 1, 10, "04-05", wh=2, hour=3),
                    L(5, -1, 0, "04-06", wh=1)])
        self.assertEqual(r.values[5], D("-10.00"))


if __name__ == "__main__":
    unittest.main()
