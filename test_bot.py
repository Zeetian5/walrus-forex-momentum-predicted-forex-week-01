#!/usr/bin/env python3
"""Offline unit tests for the forex bot: signal, sizing caps, order
planning, stops, market hours, day split and the bind nonce."""

import math
import tempfile
import unittest
from datetime import datetime, timezone
from decimal import Decimal
from pathlib import Path

import bot
from bind import bind_nonce


def series(start: float, drift_per_hour: float, n: int = 400) -> list[float]:
    return [start * math.exp(drift_per_hour * i) *
            (1.0 + 0.0004 * math.sin(i / 7.0)) for i in range(n)]


PRICES = {
    "EUR-USD.MASSIVE_FX": 1.07, "GBP-USD.MASSIVE_FX": 1.28,
    "USD-JPY.MASSIVE_FX": 162.0, "AUD-USD.MASSIVE_FX": 0.65,
    "USD-CHF.MASSIVE_FX": 0.86, "USD-CAD.MASSIVE_FX": 1.44,
    "EUR-GBP.MASSIVE_FX": 0.84, "EUR-JPY.MASSIVE_FX": 173.0,
    "USD-MXN.MASSIVE_FX": 19.9,
}


class SignalTests(unittest.TestCase):
    def test_uptrend_scores_positive_downtrend_negative(self):
        up = bot.trend_signal("EUR-USD.MASSIVE_FX", series(1.05, 0.0002))
        down = bot.trend_signal("EUR-USD.MASSIVE_FX", series(1.10, -0.0002))
        self.assertGreater(up.score, 0.3)
        self.assertLess(down.score, -0.3)

    def test_flat_series_stays_inside_deadband(self):
        flat = bot.trend_signal("EUR-USD.MASSIVE_FX", series(1.07, 0.0))
        self.assertLess(abs(flat.score), bot.DEADBAND + 0.2)


class SizingTests(unittest.TestCase):
    def signals(self, score: float) -> list[bot.Signal]:
        return [bot.Signal(s, PRICES[s], score, 0.005) for s in bot.PAIRS]

    def test_gross_and_usd_net_caps_hold(self):
        weights = bot.target_weights(self.signals(1.0))
        gross = sum(abs(w) for w in weights.values())
        net_usd = sum(w * bot.usd_delta_sign(s) for s, w in weights.items())
        self.assertLessEqual(gross, bot.GROSS_SOFT + 1e-9)
        self.assertLessEqual(abs(net_usd), bot.USD_NET_CAP + 1e-9)
        for symbol, weight in weights.items():
            self.assertLessEqual(abs(weight), bot.PAIRS[symbol][1] * 1.6)

    def test_deadband_pairs_get_zero_weight(self):
        weights = bot.target_weights(self.signals(0.05))
        self.assertTrue(all(w == 0.0 for w in weights.values()))

    def test_scale_zero_flattens(self):
        weights = bot.target_weights(self.signals(1.0), scale=0.0)
        self.assertTrue(all(w == 0.0 for w in weights.values()))

    def test_usd_per_unit(self):
        self.assertAlmostEqual(
            bot.usd_per_unit("EUR-USD.MASSIVE_FX", PRICES), 1.07)
        self.assertEqual(bot.usd_per_unit("USD-JPY.MASSIVE_FX", PRICES), 1.0)
        self.assertAlmostEqual(
            bot.usd_per_unit("EUR-JPY.MASSIVE_FX", PRICES), 1.07)

    def test_qty_whole_units(self):
        qty = bot.qty_for_notional(100_000, "EUR-USD.MASSIVE_FX", PRICES)
        self.assertEqual(qty, Decimal(93457))
        qty = bot.qty_for_notional(100_000, "USD-JPY.MASSIVE_FX", PRICES)
        self.assertEqual(qty, Decimal(100000))


class PlanningTests(unittest.TestCase):
    def plan(self, targets, positions, allow_opens=True, stopped=()):
        return bot.plan_orders(
            equity=100_000, targets=targets, positions=positions,
            prices=PRICES, allow_opens=allow_opens, stopped=set(stopped))

    def test_open_slice_capped_and_tagged_fx(self):
        orders = self.plan({"EUR-USD.MASSIVE_FX": 1.6}, {})
        self.assertEqual(len(orders), 1)
        self.assertEqual(orders[0].side, "buy")
        self.assertLessEqual(float(orders[0].qty) * 1.07,
                             bot.ORDER_SLICE * 100_000 + 1)
        body = orders[0].body("mf1.deadbeef.1")
        self.assertEqual(body["asset_class"], "fx")
        self.assertEqual(body["client_order_id"], "mf1.deadbeef.1")

    def test_short_open_is_sell(self):
        orders = self.plan({"USD-JPY.MASSIVE_FX": -1.6}, {})
        self.assertEqual(orders[0].side, "sell")
        self.assertEqual(orders[0].position_effect, "open")

    def test_flip_closes_exact_held_first(self):
        positions = {"EUR-USD.MASSIVE_FX": {"qty": "50000"}}
        orders = self.plan({"EUR-USD.MASSIVE_FX": -1.0}, positions)
        self.assertEqual(len(orders), 1)
        self.assertEqual(orders[0].qty, Decimal("50000"))
        self.assertEqual(orders[0].position_effect, "close")

    def test_small_delta_inside_band_ignored(self):
        positions = {"EUR-USD.MASSIVE_FX": {"qty": "93457"}}
        orders = self.plan({"EUR-USD.MASSIVE_FX": 1.05}, positions)
        self.assertEqual(orders, [])

    def test_no_opens_when_disallowed_but_closes_flow(self):
        positions = {"GBP-USD.MASSIVE_FX": {"qty": "-20000"}}
        orders = self.plan({"EUR-USD.MASSIVE_FX": 1.6,
                            "GBP-USD.MASSIVE_FX": 0.0}, positions,
                           allow_opens=False)
        self.assertEqual(len(orders), 1)
        self.assertEqual(orders[0].position_effect, "close")
        self.assertEqual(orders[0].side, "buy")  # covering a short

    def test_stopped_symbol_target_zeroed(self):
        positions = {"AUD-USD.MASSIVE_FX": {"qty": "30000"}}
        orders = self.plan({"AUD-USD.MASSIVE_FX": 1.0}, positions,
                           stopped={"AUD-USD.MASSIVE_FX"})
        self.assertEqual(len(orders), 1)
        self.assertEqual(orders[0].qty, Decimal("30000"))


class StopTests(unittest.TestCase):
    def state(self) -> bot.State:
        tmp = tempfile.mkdtemp()
        return bot.State(Path(tmp) / "state.json")

    def test_hard_stop_and_trailing_lock(self):
        state = self.state()
        positions = {"EUR-USD.MASSIVE_FX": {"qty": "10000",
                                            "avg_cost": "1.0700"}}
        prices = dict(PRICES, **{"EUR-USD.MASSIVE_FX": 1.0630})  # -0.65%
        self.assertIn("EUR-USD.MASSIVE_FX",
                      bot.stopped_symbols(positions, prices, state))
        state2 = self.state()
        prices = dict(PRICES, **{"EUR-USD.MASSIVE_FX": 1.0780})  # +0.75%
        self.assertEqual(bot.stopped_symbols(positions, prices, state2),
                         set())
        prices = dict(PRICES, **{"EUR-USD.MASSIVE_FX": 1.0720})  # +0.19%
        self.assertIn("EUR-USD.MASSIVE_FX",
                      bot.stopped_symbols(positions, prices, state2))


class CalendarTests(unittest.TestCase):
    def test_market_hours_weekend_and_holiday(self):
        # Sun 2026-12-27 19:00 UTC = 14:00 NY: still closed.
        self.assertFalse(bot.market_open(
            datetime(2026, 12, 27, 19, 0, tzinfo=timezone.utc)))
        # Sun 22:30 UTC = 17:30 NY: open.
        self.assertTrue(bot.market_open(
            datetime(2026, 12, 27, 22, 30, tzinfo=timezone.utc)))
        # Thu 2026-12-31 23:00 UTC: holiday closure.
        self.assertFalse(bot.market_open(
            datetime(2026, 12, 31, 23, 0, tzinfo=timezone.utc)))
        # Mon 2027-01-04 15:00 UTC: final trading day, open.
        self.assertTrue(bot.market_open(
            datetime(2027, 1, 4, 15, 0, tzinfo=timezone.utc)))

    def test_trading_day_splits_at_17_ny(self):
        before = datetime(2026, 12, 28, 21, 59, tzinfo=timezone.utc)
        after = datetime(2026, 12, 28, 22, 1, tzinfo=timezone.utc)
        self.assertEqual(bot.trading_day(before), "2026-12-28")
        self.assertEqual(bot.trading_day(after), "2026-12-29")


class BindTests(unittest.TestCase):
    def test_nonce_shape_and_determinism(self):
        nonce = bind_nonce("predicted-forex-week-01",
                           "01a22307-dc05-701c-9c9a-a7b3ac58a8a2",
                           "agt_example")
        self.assertTrue(nonce.startswith("mf1:"))
        self.assertEqual(len(nonce), 44)
        self.assertEqual(nonce, bind_nonce(
            "predicted-forex-week-01",
            "01a22307-dc05-701c-9c9a-a7b3ac58a8a2", "agt_example"))
        self.assertNotEqual(nonce, bind_nonce(
            "predicted-perps-week-01",
            "01a22307-dc05-701c-9c9a-a7b3ac58a8a2", "agt_example"))


class StateTests(unittest.TestCase):
    def test_seq_persists_across_restarts(self):
        tmp = tempfile.mkdtemp()
        path = Path(tmp) / "state.json"
        self.assertEqual(bot.State(path).next_seq(), 1)
        self.assertEqual(bot.State(path).next_seq(), 2)


if __name__ == "__main__":
    unittest.main()
