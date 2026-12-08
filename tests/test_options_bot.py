import csv
import os
import sys
import tempfile
import types
import unittest
from datetime import datetime
from zoneinfo import ZoneInfo

# options_bot imports yfinance at module load; tests are offline and must not call Yahoo.
sys.modules.setdefault("yfinance", types.ModuleType("yfinance"))
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import pandas as pd
import options_bot as bot


class FairPriceEvTests(unittest.TestCase):
    spot = 100.0
    iv = 0.30
    days = 45

    def assert_fair_ev_zero(self, legs, entry_cost=None):
        model_value = bot.expected_terminal_payoff(
            legs, self.spot, self.iv, self.days
        )
        if entry_cost is None:
            entry_cost = model_value
        ev = bot.expected_value(
            legs, entry_cost, self.spot, self.iv, self.days
        )
        self.assertAlmostEqual(ev, 0.0, places=9)

    def test_long_call_and_put(self):
        self.assert_fair_ev_zero([(1, "call", 100)])
        self.assert_fair_ev_zero([(1, "put", 100)])

    def test_debit_verticals(self):
        self.assert_fair_ev_zero([(1, "call", 100), (-1, "call", 105)])
        self.assert_fair_ev_zero([(1, "put", 100), (-1, "put", 95)])

    def test_credit_spreads(self):
        # Signed model value is negative (a liability); fair credit is its absolute
        # value and signed entry cost is therefore negative.
        self.assert_fair_ev_zero([(-1, "put", 95), (1, "put", 90)])
        self.assert_fair_ev_zero([(-1, "call", 105), (1, "call", 110)])

    def test_straddle_strangle_condor_butterfly(self):
        self.assert_fair_ev_zero([(1, "call", 100), (1, "put", 100)])
        self.assert_fair_ev_zero([(1, "call", 105), (1, "put", 95)])
        self.assert_fair_ev_zero([
            (-1, "put", 95), (1, "put", 90),
            (-1, "call", 105), (1, "call", 110),
        ])
        self.assert_fair_ev_zero([
            (1, "call", 95), (-2, "call", 100), (1, "call", 105),
        ])

    def test_calendar_fair_price(self):
        fair_cost = (
            bot.bs_call_price(self.spot, 100, self.iv, 45)
            - bot.bs_call_price(self.spot, 100, self.iv, 15)
        )
        ev = bot.expected_calendar_ev(
            self.spot, 100, self.iv, self.iv,
            near_days=15, remaining_days=30, entry_cost=fair_cost,
        )
        self.assertAlmostEqual(ev, 0.0, delta=0.01)

    def test_butterfly_no_phantom_edge(self):
        legs = [(1, "call", 95), (-2, "call", 100), (1, "call", 105)]
        fair_cost = bot.expected_terminal_payoff(legs, self.spot, self.iv, self.days)
        self.assertAlmostEqual(fair_cost, 0.93, delta=0.02)
        self.assertAlmostEqual(
            bot.expected_value(legs, fair_cost, self.spot, self.iv, self.days),
            0.0, places=9,
        )


class DividendYieldTests(unittest.TestCase):
    def test_yahoo_percentage_points_are_divided_by_100(self):
        cases = {
            0.31: 0.0031,
            0.47: 0.0047,
            0.85: 0.0085,
            1.0: 0.01,
            1.03: 0.0103,
            3.2: 0.032,
        }
        for raw, expected in cases.items():
            with self.subTest(raw=raw):
                self.assertAlmostEqual(bot.normalize_dividend_yield(raw), expected)

    def test_missing_zero_and_implausible_yields_return_zero(self):
        for raw in (None, 0, 0.0, -0.47, float("nan"), float("inf"), 47, 85, 100):
            with self.subTest(raw=raw):
                self.assertEqual(bot.normalize_dividend_yield(raw), 0.0)

    def test_get_dividend_yield_uses_percentage_point_units(self):
        class FakeTicker:
            def __init__(self, ticker):
                self.info = {"dividendYield": 0.47}

        original_ticker = getattr(bot.yf, "Ticker", None)
        bot.yf.Ticker = FakeTicker
        bot.get_dividend_yield.cache_clear()
        try:
            self.assertAlmostEqual(bot.get_dividend_yield("QQQ"), 0.0047)
        finally:
            bot.get_dividend_yield.cache_clear()
            if original_ticker is None:
                del bot.yf.Ticker
            else:
                bot.yf.Ticker = original_ticker


class SkewAwareValuationTests(unittest.TestCase):
    spot = 100.0
    days = 38

    def test_put_skew_fair_quotes_no_phantom_edge(self):
        # Normal put skew: lower-strike short put carries higher IV.
        long_leg = {"strike": 100, "impliedVolatility": 0.28}
        short_leg = {"strike": 95, "impliedVolatility": 0.36}
        fair_long = bot.bs_put_price(self.spot, 100, 0.28, self.days)
        fair_short = bot.bs_put_price(self.spot, 95, 0.36, self.days)
        # Cross a realistic $0.05 spread on each leg: buy ask, sell bid.
        net_debit = (fair_long + 0.025) - (fair_short - 0.025)
        metrics = bot.debit_vertical_metrics(
            "put", long_leg, short_leg, net_debit, self.spot, self.days
        )
        # EV is exactly the negative spread cost, not phantom positive edge.
        self.assertAlmostEqual(metrics["ev"], -0.05, places=9)
        self.assertLess(metrics["ev"], 0)
        # The old flat-average-IV method manufactured positive EV here.
        flat_ev = bot.expected_value(
            [(1, "put", 100), (-1, "put", 95)],
            net_debit, self.spot, (0.28 + 0.36) / 2, self.days,
        )
        self.assertGreater(flat_ev, 0.10)
        self.assertTrue(0.0 < metrics["prob_profit"] < 1.0)
        # Breakeven IV is interpolated between the leg IVs, not averaged flat.
        self.assertTrue(0.28 < metrics["breakeven_iv"] < 0.36)

    def test_call_skew_fair_quotes_no_phantom_edge(self):
        # Call skew: higher-strike short call carries lower IV.
        long_leg = {"strike": 100, "impliedVolatility": 0.30}
        short_leg = {"strike": 105, "impliedVolatility": 0.24}
        fair_long = bot.bs_call_price(self.spot, 100, 0.30, self.days)
        fair_short = bot.bs_call_price(self.spot, 105, 0.24, self.days)
        net_debit = (fair_long + 0.025) - (fair_short - 0.025)
        metrics = bot.debit_vertical_metrics(
            "call", long_leg, short_leg, net_debit, self.spot, self.days
        )
        self.assertAlmostEqual(metrics["ev"], -0.05, places=9)
        self.assertLess(metrics["ev"], 0)
        self.assertTrue(0.0 < metrics["prob_profit"] < 1.0)
        self.assertTrue(0.24 < metrics["breakeven_iv"] < 0.30)

    def test_leg_iv_value_at_mid_quotes_equals_fair_debit(self):
        value = bot.leg_iv_model_value(
            [(1, "put", 100, 0.28), (-1, "put", 95, 0.36)],
            self.spot, self.days,
        )
        fair = (bot.bs_put_price(self.spot, 100, 0.28, self.days)
                - bot.bs_put_price(self.spot, 95, 0.36, self.days))
        self.assertAlmostEqual(value, fair, places=12)

    def test_iv_interpolation_clamps_outside_range(self):
        points = [(95, 0.36), (100, 0.28)]
        self.assertEqual(bot.interpolate_iv_for_strike(90, points), 0.36)
        self.assertEqual(bot.interpolate_iv_for_strike(110, points), 0.28)
        mid = bot.interpolate_iv_for_strike(97.5, points)
        self.assertTrue(0.28 < mid < 0.36)


class PaperLogTests(unittest.TestCase):
    def setup(self, **overrides):
        row = {
            "ticker": "SPY", "type": "Debit Vertical", "option_type": "call",
            "direction": "bullish", "expiration": "2026-09-18",
            "long_strike": 650, "short_strike": 655, "net_cost": 1.50,
            "max_profit": 3.50, "prob_profit": 0.40, "ev": -0.05,
            "model_iv": 0.20, "data_as_of": "2026-08-03T10:00:00-04:00",
            "spot_date": "2026-08-03", "data_stale": "no",
        }
        row.update(overrides)
        return row

    def test_schema_and_dedupe(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = os.path.join(tmp, "paper_log.csv")
            self.assertEqual(bot.log_setups_to_csv([self.setup(), self.setup()], path), 1)
            self.assertEqual(bot.log_setups_to_csv([self.setup()], path), 0)
            self.assertEqual(bot.log_setups_to_csv([self.setup(short_strike=660)], path), 1)
            with open(path, newline="") as f:
                rows = list(csv.DictReader(f))
            self.assertEqual(len(rows), 2)
            self.assertEqual(rows[0]["schema_version"], bot.PAPER_LOG_SCHEMA_VERSION)
            self.assertEqual(rows[0]["paper_only"], "yes")

    def test_header_mismatch_refuses_append(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = os.path.join(tmp, "paper_log.csv")
            with open(path, "w", newline="") as f:
                f.write("old,header\n1,2\n")
            with self.assertRaises(ValueError):
                bot.log_setups_to_csv([self.setup()], path)
            with open(path) as f:
                self.assertEqual(f.read(), "old,header\n1,2\n")


class DataGuardTests(unittest.TestCase):
    def test_market_hours(self):
        tz = ZoneInfo("America/New_York")
        monday_open = datetime(2026, 8, 3, 10, 0, tzinfo=tz)
        monday_closed = datetime(2026, 8, 3, 17, 0, tzinfo=tz)
        saturday = datetime(2026, 8, 8, 10, 0, tzinfo=tz)
        self.assertTrue(bot.market_status(monday_open)[0])
        self.assertFalse(bot.market_status(monday_closed)[0])
        self.assertFalse(bot.market_status(saturday)[0])

    def test_stale_spot_bar(self):
        tz = ZoneInfo("America/New_York")
        now = datetime(2026, 8, 3, 10, 0, tzinfo=tz)
        self.assertFalse(bot.spot_bar_is_stale("2026-08-03", now))
        self.assertTrue(bot.spot_bar_is_stale("2026-07-31", now))
        self.assertTrue(bot.spot_bar_is_stale("", now))

    def test_missing_iv_and_crossed_quotes_rejected(self):
        df = pd.DataFrame([
            {"strike": 100, "bid": 1.0, "ask": 1.1, "openInterest": 1000, "impliedVolatility": 0.25},
            {"strike": 105, "bid": 0.5, "ask": 0.55, "openInterest": 1000, "impliedVolatility": None},
            {"strike": 110, "bid": 0.5, "ask": 0.55, "openInterest": 1000, "impliedVolatility": 0.00001},
            {"strike": 115, "bid": 0.6, "ask": 0.55, "openInterest": 1000, "impliedVolatility": 0.25},
        ])
        filtered = bot.filter_contract_liquidity(df)
        self.assertEqual(filtered["strike"].tolist(), [100])


class PaperDefaultsTests(unittest.TestCase):
    def test_only_debit_verticals_enabled(self):
        self.assertTrue(bot.PAPER_ONLY)
        self.assertEqual(bot.ENABLED_PAPER_STRATEGIES, {"Debit Vertical"})
        self.assertTrue(bot.EXPERIMENTAL_STRATEGIES.isdisjoint(bot.ENABLED_PAPER_STRATEGIES))

    def test_trimmed_universe_excludes_leveraged_inverse(self):
        self.assertLessEqual(len(bot.PAPER_UNIVERSE), 50)
        self.assertTrue({"SOXL", "SOXS", "SQQQ", "TQQQ", "UVXY", "VXX"}.isdisjoint(bot.PAPER_UNIVERSE))


if __name__ == "__main__":
    unittest.main()
