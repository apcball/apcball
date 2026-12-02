"""A return of received stock leaves at the cost it came in at (IMCP005734, April 2026).

Production data: 3 units are received from a customer at 6504.37 each and sent back
the same day; older lots of the product sit in the queue at about 4100 each.
The return must carry the receipt's cost and leave the older lots alone. Today a
negative layer is always priced from the oldest lots (`run_out`), so the return
takes 12336.03 and 7177.08 stays behind on the receipt.
"""
import unittest

from fifo_replay.engine import replay
from fifo_replay.tests.helpers import D, L, T


def imcp_layers(**ret):
    return [
        L(1, 3, 12300, "03-31", hour=0),                       # older stock, 4100 each
        L(2, 3, "19513.11", "03-31", move=137345, hour=1),       # receipt, 6504.37 each
        L(3, -3, "-19513.11", "03-31", move=317791, hour=2,      # its return
          kind="return_out", origin_move_id=137345, **ret),
        L(4, -3, -1, "04-02", move=400),                         # a later sale
    ]


class TestReturnOfReceipt(unittest.TestCase):
    def test_return_takes_the_cost_of_the_receipt_it_returns(self):
        r = replay(imcp_layers())
        self.assertEqual(r.values[3], D("-19513.11"))

    def test_older_lots_stay_in_the_queue_for_the_next_sale(self):
        r = replay(imcp_layers())
        self.assertEqual(r.values[4], D("-12300.00"))

    def test_receipt_and_return_cancel_each_other(self):
        r = replay(imcp_layers())
        self.assertEqual(r.values[2] + r.values[3], D("0.00"))

    def test_partial_return_takes_its_share_of_the_receipt(self):
        layers = imcp_layers()
        layers[2] = L(3, -1, "-19513.11", "03-31", move=317791, hour=2, kind="return_out",
                     origin_move_id=137345)
        r = replay(layers)
        self.assertEqual(r.values[3], D("-6504.37"))

    def test_book_and_queue_stay_equal_when_the_lot_cost_differs(self):
        # 4170 wh 9: the receipt was moved out and back in at another cost
        layers = [L(1, 1, "2423.57", "03-31", move=10, hour=0),
                  L(2, -1, "-2423.57", "03-31", kind="transfer", move=20, hour=1),
                  L(3, 1, "2434.01", "03-31", kind="transfer", move=20, hour=1, wh=2),
                  L(4, -1, "-1", "04-01", kind="return_out", move=30,
                    origin_move_id=10, wh=2)]
        r = replay(layers)
        self.assertEqual(r.values[3] + r.values[4], D("0.00"))


class TestReturnOfTransfer(unittest.TestCase):
    """A transfer sent back takes the lots that arrived by it, not the oldest ones."""

    def layers(self, **back):
        return [
            L(1, 1, 100, "04-01", wh=1, move=101),            # stock in wh 1, 100
            L(2, 1, 50, "04-01", wh=2, move=102, hour=1),     # older stock in wh 2, 50
            T(3, -1, "04-02", 1, 10),                          # wh 1 -> wh 2
            T(4, 1, "04-02", 2, 10),
            T(5, -1, "04-03", 2, 20, origin_move_id=10, **back),   # sent back
            T(6, 1, "04-03", 1, 20, origin_move_id=10, **back),
        ]

    def test_incoming_leg_gets_the_cost_it_left_with(self):
        r = replay(self.layers())
        self.assertEqual((r.values[4], r.values[5], r.values[6]),
                         (D("100.00"), D("-100.00"), D("100.00")))

    def test_older_lot_of_the_destination_stays_in_the_queue(self):
        r = replay(self.layers() + [L(9, -1, -1, "04-04", wh=2, move=900)])
        self.assertEqual(r.values[9], D("-50.00"))


if __name__ == "__main__":
    unittest.main()
