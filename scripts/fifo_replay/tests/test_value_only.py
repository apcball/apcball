import unittest

from fifo_replay.engine import replay
from fifo_replay.model import apply_month
from fifo_replay.tests.helpers import D, L, LC, T
from fifo_replay.verify import check


def codes(result):
    return [i.code for i in result.issues]


class TestValueOnly(unittest.TestCase):
    def test_lc_only_in_stock_share(self):
        r = replay([L(1, 10, 100, "04-01"), L(2, -6, 0, "04-02"), LC(3, 50, "04-03")],
                   {(9, 1): D(50)})
        self.assertEqual(r.values[3], D("20.00"))
        self.assertEqual(r.queue[0].value, D("60.00"))
        self.assertEqual(codes(r), ["lc_consumed"])
        self.assertIn("30.00", r.issues[0].detail)

    def test_lc_follows_transferred_stock_with_insert(self):
        r = replay([L(1, 10, 100, "04-01"), T(2, -5, "04-02", 1, 50), T(3, 5, "04-02", 2, 50),
                    LC(4, 50, "04-03")], {(9, 1): D(50)})
        self.assertEqual(r.values[4], D("25.00"))
        self.assertEqual([(i.wh_id, i.value, i.parent_id) for i in r.inserts],
                         [(2, D("25.00"), 4)])
        self.assertEqual(r.closing[("2026-04", 1, 2)], (D(5), D("75.00")))

    def test_lc_rows_of_one_warehouse_share_pro_rata(self):
        r = replay([L(1, 10, 100, "04-01"), LC(2, 30, "04-03"), LC(3, 10, "04-03")],
                   {(9, 1): D(50)})
        self.assertEqual((r.values[2], r.values[3]), (D("37.50"), D("12.50")))

    def test_lc_after_full_consumption_is_zero(self):
        r = replay([L(1, 10, 100, "04-01"), L(2, -10, 0, "04-02"), LC(3, 50, "04-03")],
                   {(9, 1): D(50)})
        self.assertEqual(r.values[3], D("0.00"))
        self.assertEqual(r.closing[("2026-04", 1, 1)], (D(0), D("0.00")))

    def test_lc_on_same_day_as_later_receipt_still_applies(self):
        r = replay([LC(3, 50, "04-01", hour=0), L(1, 10, 100, "04-01", hour=9)],
                   {(9, 1): D(50)})
        self.assertEqual((r.values[3], codes(r)), (D("50.00"), []))

    def test_lc_dated_before_its_receipt_day_joins_the_lot_when_it_arrives(self):
        layers = [LC(3, 50, "04-01"), L(1, 10, 100, "04-02"), L(2, -10, 0, "04-03")]
        r = replay(layers, {(9, 1): D(50)})
        self.assertEqual((r.values[3], r.values[2]), (D("50.00"), D("-150.00")))
        self.assertEqual(codes(r), ["value_before_receipt"])
        self.assertEqual((r.unplaced, check(layers, r)), ({}, []))

    def test_lc_booked_a_month_before_its_receipt_balances_in_both_months(self):
        layers = [LC(3, 50, "04-20"), L(1, 10, 100, "05-02"), L(2, -10, 0, "05-03")]
        r = replay(layers, {(9, 1): D(50)})
        self.assertEqual(r.values[2], D("-150.00"))
        self.assertEqual(r.closing[("2026-04", 1, 1)], (D(0), D("50.00")))
        self.assertEqual(r.adjustments, {("2026-04", 1, 1): D("-50.00"),
                                         ("2026-05", 1, 1): D("50.00")})
        self.assertEqual(check(layers, r), [])

    def test_a_value_row_is_applied_in_the_month_its_receipt_arrives(self):
        layers = [LC(3, 50, "04-20"), L(1, 10, 100, "05-02"),
                  L(4, 10, 100, "04-02", product=2)]
        r = replay(layers, {(9, 1): D(50)})
        self.assertEqual({l.id: apply_month(r, l) for l in layers},
                         {3: "2026-05", 1: "2026-05", 4: "2026-04"})

    def test_a_landed_cost_share_inserted_late_carries_the_arrival_month(self):
        layers = [LC(4, 50, "04-20"), L(1, 10, 100, "05-02"),
                  T(2, -5, "05-02", 1, 50, hour=4), T(3, 5, "05-02", 2, 50, hour=4)]
        r = replay(layers, {(9, 1): D(50)})
        self.assertEqual([i.month for i in r.inserts], ["2026-05"])

    def test_price_diff_dated_before_its_receipt_waits_too(self):
        layers = [L(3, 0, -30, "04-20", kind="price_diff", wh=None, move=1,
                    parent_id=1, frozen=True),
                  L(1, 10, 100, "05-02")]
        r = replay(layers)
        self.assertEqual(r.queue[0].value, D("70.00"))
        self.assertEqual(r.adjustments, {("2026-05", 1, 1): D("-30.00")})
        self.assertEqual(check(layers, r), [])

    def test_lc_waits_for_its_move_not_for_the_row_it_topped_up(self):
        # the stored row hangs under a transfer layer dated after the landed cost
        layers = [L(1, 10, 100, "04-01"), LC(4, 50, "04-03", parent_id=3),
                  T(2, -5, "04-10", 1, 50), T(3, 5, "04-10", 2, 50)]
        r = replay(layers, {(9, 1): D(50)})
        self.assertEqual(codes(r), [])
        self.assertEqual((r.values[4], r.values[3]), (D("50.00"), D("75.00")))

    def test_lc_without_adjustment_line_keeps_value(self):
        r = replay([L(1, 10, 100, "04-01"), LC(3, 7, "04-02")])
        self.assertEqual((r.values[3], r.queue[0].value), (D("7.00"), D("107.00")))
        self.assertEqual(codes(r), ["lc_no_line"])

    def test_price_diff_without_warehouse_spreads_and_is_recorded(self):
        r = replay([L(1, 10, 100, "04-01"),
                    L(3, 0, -30, "04-03", kind="price_diff", wh=None, move=1,
                      parent_id=1, frozen=True)])
        self.assertEqual(r.values[3], D("-30.00"))
        self.assertEqual(r.queue[0].value, D("70.00"))
        self.assertEqual(r.nowh_value, {(1, 1): D("-30.00")})
        self.assertEqual(r.adjustments, {("2026-04", 1, 1): D("-30.00")})

    def test_target_outside_input_keeps_value_unplaced(self):
        r = replay([L(3, 0, 5, "04-03", kind="price_diff", parent_id=999)])
        self.assertEqual((r.values[3], r.unplaced), (D("5.00"), {(1, 1): D("5.00")}))
        self.assertEqual(r.adjustments, {("2026-04", 1, 1): D("-5.00")})

    def test_manual_zero_and_undecided(self):
        layers = [L(1, 10, 100, "04-01"),
                  L(3, 0, 8, "04-03", kind="manual_value", move=None, parent_id=None)]
        self.assertEqual(replay(layers, decisions={3: "zero"}).values[3], D("0.00"))
        r = replay(layers)
        self.assertEqual((r.values[3], r.queue[0].value), (D("8.00"), D("108.00")))
        self.assertEqual(codes(r), ["manual_undecided"])

    def test_vacuum_row_is_zeroed_because_parent_is_repriced(self):
        r = replay([L(1, 10, 100, "04-01"), L(2, -4, -999, "04-02", move=20),
                    L(3, 0, -12, "04-02", kind="vacuum", move=20, parent_id=2)])
        self.assertEqual((r.values[2], r.values[3]), (D("-40.00"), D("0.00")))
        self.assertEqual(r.closing[("2026-04", 1, 1)], (D(6), D("60.00")))
        self.assertIn("vacuum_zeroed", codes(r))

    def test_vacuum_row_of_precutoff_parent_is_kept(self):
        r = replay([L(3, 0, -12, "04-02", kind="vacuum", parent_id=999)])
        self.assertEqual((r.values[3], r.unplaced), (D("-12.00"), {(1, 1): D("-12.00")}))

    def test_price_diff_after_stock_left_its_warehouse_is_unplaced(self):
        r = replay([L(1, 10, 100, "04-01"), T(2, -10, "04-02", 1, 50),
                    T(3, 10, "04-02", 2, 50),
                    L(4, 0, -30, "04-03", kind="price_diff", move=1, parent_id=1,
                      frozen=True)])
        self.assertEqual(r.unplaced, {(1, 1): D("-30.00")})
        self.assertEqual(r.queue[0].value, D("100.00"))
        self.assertEqual(r.values[4], D("-30.00"))

    def test_value_rows_of_blocked_product_are_dropped(self):
        r = replay([L(1, -1, 0, "04-02"), LC(3, 50, "04-03")], {(9, 1): D(50)})
        self.assertEqual((r.values, r.inserts), ({}, []))

    def test_landed_cost_without_a_move_has_no_target(self):
        r = replay([L(1, 10, 100, "04-01", move=None),
                    LC(3, 7, "04-02", move=None, parent_id=None)])
        self.assertEqual((r.values[3], r.queue[0].value), (D("7.00"), D("100.00")))
        self.assertEqual(r.unplaced, {(1, 1): D("7.00")})


if __name__ == "__main__":
    unittest.main()
