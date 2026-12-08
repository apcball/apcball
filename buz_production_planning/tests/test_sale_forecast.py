from datetime import date

from odoo import Command
from odoo.exceptions import UserError
from odoo.tests.common import tagged

from odoo.addons.buz_production_planning.engine.mrp_netting import solve, spread_month

from .common import MONDAY, PlanCommon


@tagged('post_install', '-at_install')
class TestSaleForecastEngine(PlanCommon):
    """Pure netting with a sale forecast (no database stock)."""

    def _solve(self, products, **kw):
        return solve(self.data(products, **kw))

    def test_spread_month_by_day(self):
        # Buckets from Mon 2026-11-16: [16-22 Nov] [23-29 Nov] [30 Nov-6 Dec] [7-13 Dec]
        out = spread_month(date(2026, 12, 20), 310.0, MONDAY, 4)
        self.assertEqual([round(q, 6) for q in out], [0, 0, 60, 70], "10 a day, any day picks the month")
        out = spread_month(date(2026, 11, 1), 300.0, MONDAY, 4)
        self.assertEqual([round(q, 6) for q in out], [70, 70, 10, 0], "days before the plan start are dropped")
        self.assertEqual(spread_month(date(2027, 3, 1), 100.0, MONDAY, 4), [0.0] * 4, "beyond horizon")

    def test_sale_forecast_replaces_average(self):
        res = self._solve(
            self.fg, n=2, forecast_avg={self.fg.id: 50.0}, sale_forecast={(self.fg.id, 1): 20.0},
            sale_forecast_refs={(self.fg.id, 1): 'SF/TEST'})
        forecast = {d['bucket_start']: d for d in res.demand if d['source'] == 'forecast'}
        self.assertEqual(forecast[MONDAY]['qty'], 50, "no sale forecast in week 0: average stays")
        week1 = forecast[self.data(self.fg).bucket_date(1)]
        self.assertEqual((week1['qty'], week1['origin_ref']), (20, 'SF/TEST'))
        self.assertEqual(sum(s['qty'] for s in res.suggestions), 70)

    def test_sale_forecast_is_max_with_delivery(self):
        res = self._solve(
            self.fg, n=1, delivery={self.fg.id: self.bk({0: 10}, 1)}, sale_forecast={(self.fg.id, 0): 7.0})
        self.assertEqual(res.suggestions[0]['qty'], 10, "open orders already cover the forecast")
        res = self._solve(
            self.fg, n=1, delivery={self.fg.id: self.bk({0: 10}, 1)}, sale_forecast={(self.fg.id, 0): 15.0})
        self.assertEqual(res.suggestions[0]['qty'], 15)

    def test_run_manual_beats_sale_forecast(self):
        res = self._solve(
            self.fg, n=1, sale_forecast={(self.fg.id, 0): 40.0}, manual={(self.fg.id, 0): 5.0})
        self.assertEqual(res.suggestions[0]['qty'], 5)

    def test_sale_forecast_counts_when_method_none(self):
        params = {self.fg.id: {'forecast_method': 'none'}}
        res = self._solve(
            self.fg, n=1, params=params, forecast_avg={self.fg.id: 50.0},
            sale_forecast={(self.fg.id, 0): 8.0})
        self.assertEqual(res.suggestions[0]['qty'], 8, "method none drops only the average")


@tagged('post_install', '-at_install')
class TestSaleForecastDocument(PlanCommon):
    """Document rules and the compute through the database."""

    def setUp(self):
        super().setUp()
        self.prod = self._product('SF')
        self.wh = self.env['stock.warehouse'].create({'name': 'TEST SF WH', 'code': 'TSF'})

    def _forecast(self, qty=310.0, month=date(2026, 12, 1), user=None):
        Forecast = self.env['buz.sale.forecast']
        if user:
            Forecast = Forecast.with_user(user)
        return Forecast.create({
            'line_ids': [Command.create({'product_id': self.prod.id, 'month': month, 'qty': qty})],
        })

    def _run(self):
        return self.env['buz.plan.run'].create({
            'date_from': MONDAY, 'horizon_weeks': 4, 'warehouse_ids': [Command.set(self.wh.ids)]})

    def test_month_stored_as_first_day(self):
        sf = self._forecast(month=date(2026, 12, 17))
        self.assertEqual(sf.line_ids.month, date(2026, 12, 1))
        self.assertTrue(sf.name.startswith('SF/'))

    def test_confirmed_is_locked(self):
        sf = self._forecast()
        sf.action_confirm()
        with self.assertRaises(UserError):
            sf.line_ids.qty = 1
        with self.assertRaises(UserError):
            sf.unlink()
        sf.action_draft()
        sf.line_ids.qty = 1
        self.assertEqual(sf.line_ids.qty, 1)

    def test_confirm_needs_quantity(self):
        sf = self._forecast(qty=0)
        with self.assertRaises(UserError):
            sf.action_confirm()

    def test_compute_uses_confirmed_only(self):
        sf = self._forecast()
        run = self._run()
        run.action_compute()
        self.assertFalse(run.suggestion_ids.filtered(lambda s: s.product_id == self.prod), "draft ignored")

        sf.action_confirm()
        run.action_compute()
        mine = run.suggestion_ids.filtered(lambda s: s.product_id == self.prod)
        self.assertAlmostEqual(sum(mine.mapped('qty')), 130, msg="13 December days in the horizon x 10")
        lines = run.demand_line_ids.filtered(
            lambda d: d.product_id == self.prod and d.source == 'forecast' and d.qty > 0)
        self.assertTrue(lines)
        self.assertTrue(all(sf.name in d.origin_ref for d in lines))

        sf.action_cancel()
        run.action_compute()
        self.assertFalse(run.suggestion_ids.filtered(
            lambda s: s.product_id == self.prod and s.state == 'proposed'), "cancelled ignored")

    def test_salesperson_sees_own_only(self):
        group = self.env.ref('sales_team.group_sale_salesman')

        def user(login):
            return self.env['res.users'].create({
                **self._contact_vals(), 'name': login, 'login': login,
                'groups_id': [Command.set(group.ids)]})

        alice, bob = user('test_sf_alice'), user('test_sf_bob')
        mine = self._forecast(user=alice)
        self._forecast(user=bob)
        Forecast = self.env['buz.sale.forecast']
        seen = Forecast.with_user(alice).search([('line_ids.product_id', '=', self.prod.id)])
        self.assertEqual(seen, mine)
        self.assertEqual(len(Forecast.search([('line_ids.product_id', '=', self.prod.id)])), 2)
