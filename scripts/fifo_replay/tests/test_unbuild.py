import unittest

from fifo_replay.engine import replay
from fifo_replay.tests.helpers import C, D, L, P
from fifo_replay.verify import check

UB = "ub:1"


def U(id, qty, value, day, product, move, **kw):
    """Component receipt of an unbuild taken back on the same move."""
    return L(id, qty, value, day, kind="unproduce", product=product, move=move,
             origin_move_id=move, mo_key=UB, **kw)


def codes(result):
    return [i.code for i in result.issues]


class TestUnbuild(unittest.TestCase):
    def test_components_take_the_new_value_of_what_was_unbuilt(self):
        # stored: 20 unbuilt, 40 received; replay: 30 unbuilt
        layers = [L(1, 2, 30, "04-01"), C(2, -2, -20, "04-02", product=1, mo=UB),
                  P(3, 1, 30, "04-02", product=2, mo=UB),
                  P(4, 1, 10, "04-02", product=3, mo=UB)]
        r = replay(layers)
        self.assertEqual((r.values[3], r.values[4]), (D("22.50"), D("7.50")))
        self.assertEqual((check(layers, r), codes(r)), ([], []))

    def test_every_unbuilt_line_counts(self):
        layers = [L(1, 2, 30, "04-01"), L(5, 1, 6, "04-01", product=9),
                  C(2, -2, -20, "04-02", product=1, mo=UB),
                  C(6, -1, -1, "04-02", product=9, mo=UB),
                  P(3, 1, 10, "04-02", product=2, mo=UB)]
        r = replay(layers)
        self.assertEqual(r.values[3], D("36.00"))

    def test_component_stored_at_zero_stays_at_zero(self):
        layers = [L(1, 2, 30, "04-01"), C(2, -2, -20, "04-02", product=1, mo=UB),
                  P(3, 1, 0, "04-02", product=2, mo=UB),
                  P(4, 1, 10, "04-02", product=3, mo=UB)]
        r = replay(layers)
        self.assertEqual((r.values[3], r.values[4]), (D("0.00"), D("30.00")))

    def test_all_components_at_zero_keep_their_value_and_are_reported(self):
        layers = [L(1, 2, 30, "04-01"), C(2, -2, -20, "04-02", product=1, mo=UB),
                  P(3, 1, 0, "04-02", product=2, mo=UB)]
        r = replay(layers)
        self.assertEqual(r.values[3], D("0"))
        self.assertEqual(codes(r), ["unbuild_unbalanced"])
        self.assertEqual(check(layers, r), [])

    def test_rounding_remainder_goes_to_the_biggest_component(self):
        layers = [L(1, 1, 40, "04-01"), C(2, -1, -30, "04-02", product=1, mo=UB),
                  P(3, 1, 10, "04-02", product=2, mo=UB),
                  P(4, 1, 10, "04-02", product=3, mo=UB),
                  P(5, 1, 10, "04-02", product=4, mo=UB)]
        r = replay(layers)
        self.assertEqual(sorted(r.values[i] for i in (3, 4, 5)),
                         [D("13.33"), D("13.33"), D("13.34")])
        self.assertEqual(check(layers, r), [])

    def test_component_taken_back_carries_no_value_of_the_unbuilt_product(self):
        # product 2 is received and taken back on move 30: only product 3 stays
        layers = [L(1, 2, 30, "04-01"), C(2, -2, -20, "04-02", product=1, mo=UB),
                  P(3, 1, 10, "04-02", product=2, mo=UB, move=30),
                  U(5, -1, -7, "04-02", product=2, move=30),
                  P(4, 1, 10, "04-02", product=3, mo=UB)]
        r = replay(layers)
        self.assertEqual(r.values[4], D("30.00"))
        self.assertEqual(r.values[3], -r.values[5])
        self.assertEqual(sum(r.values[i] for i in (2, 3, 4, 5)), D("0"))
        self.assertEqual((check(layers, r), codes(r)), ([], []))
        self.assertEqual([(lot.product_id, lot.value) for lot in r.queue], [(3, D("30.00"))])

    def test_component_partly_taken_back(self):
        layers = [L(1, 2, 30, "04-01"), C(2, -2, -20, "04-02", product=1, mo=UB),
                  P(3, 2, 20, "04-02", product=2, mo=UB, move=30),
                  U(5, -1, -7, "04-02", product=2, move=30),
                  P(4, 1, 10, "04-02", product=3, mo=UB)]
        r = replay(layers)
        self.assertEqual((r.values[3], r.values[5], r.values[4]),
                         (D("30.00"), D("-15.00"), D("15.00")))
        self.assertEqual(check(layers, r), [])

    def test_cancelled_unbuild_keeps_component_values(self):
        # the unbuilt product comes back and every component is taken back
        layers = [L(1, 2, 30, "04-01"),
                  C(2, -2, -20, "04-02", product=1, mo=UB, move=20),
                  L(6, 2, 20, "04-02", kind="return_in", move=20, origin_move_id=20,
                    mo_key=UB),
                  P(3, 1, 10, "04-02", product=2, mo=UB, move=30),
                  U(5, -1, -7, "04-02", product=2, move=30)]
        r = replay(layers)
        self.assertEqual((r.values[2], r.values[6]), (D("-30.00"), D("30.00")))
        self.assertEqual((r.values[3], r.values[5]), (D("10"), D("-10")))
        self.assertEqual((check(layers, r), codes(r)), ([], []))

    def test_unbuild_without_unbuilt_layers_keeps_component_values(self):
        layers = [P(3, 1, 10, "04-02", product=2, mo=UB)]
        r = replay(layers)
        self.assertEqual((r.values[3], codes(r)), (D("10"), []))

    def test_manufacturing_order_still_keeps_its_overhead(self):
        r = replay([L(1, 2, 30, "04-01"), C(2, -2, -20, "04-02", product=1),
                    P(3, 1, 25, "04-02", product=2)])
        self.assertEqual(r.values[3], D("35.00"))


if __name__ == "__main__":
    unittest.main()
