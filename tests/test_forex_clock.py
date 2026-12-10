from datetime import date, time
from importlib.util import find_spec
import unittest

if any(find_spec(name) is None for name in ("duckdb", "numpy")):
    raise unittest.SkipTest("Install requirements-scalping.txt to run forex replay tests")

import numpy as np

from trading_engine.forex_clock import BAR_MS, RULES, funded_summary, order_prices, settlement_day, simulate, utc_ms
from trading_engine.forex_margin import margin_fill


class ForexClockTests(unittest.TestCase):
    def test_margin_gate_rejects_entry_without_enough_collateral(self):
        times = np.arange(2) * BAR_MS
        quotes = dict(bid=dict(open=[1.0, 1.0]),
                      ask=dict(timestamp=times, open=[1.0001, 1.0001]))
        signal = dict(pair="EURUSD", direction=-1, entry=1.0, entry_ms=0, exit_bar_ms=BAR_MS)
        self.assertTrue(margin_fill(quotes, signal, 100, 2000, 0.000035, .05)["entry_rejected"])

    def test_margin_liquidation_uses_open_on_gap_and_respects_earlier_stop(self):
        times = np.arange(2) * BAR_MS
        quotes = dict(bid=dict(open=[1.0, 1.129], high=[1.119, 1.13]),
                      ask=dict(timestamp=times, open=[1.0001, 1.13], high=[1.12, 1.131]))
        signal = dict(pair="EURUSD", direction=-1, entry=1.0, entry_ms=0, exit_bar_ms=BAR_MS,
                      reason="clock", stop=1.15)
        result = margin_fill(quotes, signal, 100, 1000, 0.000035, .05)
        self.assertEqual((result["reason"], result["exit"], result["exit_bar_ms"]),
                         ("liquidation_intrabar", 1.12, 0))
        quotes["ask"]["high"][0] = 1.001
        quotes["bid"]["high"][0] = 1.0009
        result = margin_fill(quotes, signal, 100, 1000, 0.000035, .05)
        self.assertEqual((result["reason"], result["exit"], result["exit_bar_ms"]),
                         ("liquidation_at_open", 1.13, BAR_MS))
        quotes["ask"]["high"][0] = 1.12
        quotes["bid"]["high"][0] = 1.119
        result = margin_fill(quotes, dict(signal, reason="stop", stop=1.01, exit_bar_ms=0),
                             100, 1000, 0.000035, .05)
        self.assertNotIn("reason", result)

    def test_usdjpy_long_checks_bid_low_and_rejects_under_double_margin(self):
        times = np.arange(2) * BAR_MS
        quotes = dict(bid=dict(timestamp=times, open=[100.0, 100.0], low=[95.0, 100.0]),
                      ask=dict(open=[100.02, 100.02], high=[100.03, 100.03]))
        signal = dict(pair="USDJPY", direction=1, entry=100.02, entry_ms=0, exit_bar_ms=BAR_MS,
                      reason="clock", stop=90.0)
        base = margin_fill(quotes, signal, 100, 1700, .000035, .05)
        self.assertEqual(base["entry_margin_usd"], 85)
        self.assertEqual((base["reason"], base["exit"]), ("liquidation_intrabar", 95.0))
        stress = margin_fill(quotes, signal, 100, 1700, .000035, .10)
        self.assertTrue(stress["entry_rejected"])

    def test_calendar_rolls_weekend_and_london_clock_tracks_dst(self):
        self.assertTrue(settlement_day(date(2025, 4, 4)))
        self.assertFalse(settlement_day(date(2025, 4, 5)))
        self.assertFalse(settlement_day(date(2025, 4, 7)))
        for day, hour in [(date(2026, 7, 1), 8), (date(2026, 12, 1), 9)]:
            self.assertEqual(utc_ms(day, time(9), "Europe/London"), utc_ms(day, time(hour), "UTC"))
            self.assertEqual(utc_ms(day, time(9, 55), "Asia/Tokyo"), utc_ms(day, time(0, 55), "UTC"))

    def test_long_stop_uses_bid_and_prices_a_gap_at_the_open(self):
        stamps = np.arange(4) * BAR_MS
        bid = dict(timestamp=stamps, close=np.array([100, 100, 99.2, 100]),
                   open=np.array([100, 100, 99.2, 100]), low=np.array([100, 99.8, 99.1, 100]))
        ask = dict(timestamp=stamps, close=bid["close"] + .02, open=bid["open"] + .02)
        entry, exit_, stop, reason, stamp = order_prices(dict(bid=bid, ask=ask), RULES[0], 1, 3)
        self.assertEqual((entry, exit_, reason, stamp), (100.02, 99.2, "stop_gap", 2 * BAR_MS))
        self.assertAlmostEqual(stop, 99.50995)

    def test_short_exit_bar_extremes_do_not_trigger_a_stop_after_exit(self):
        stamps = np.arange(3) * BAR_MS
        bid = dict(timestamp=stamps, close=np.array([1.1, 1.1, 1.09]), open=np.array([1.1, 1.1, 1.09]))
        ask = dict(timestamp=stamps, close=bid["close"] + .0001, open=bid["open"] + .0001,
                   high=np.array([1.1002, 1.1002, 1.2]))
        entry, exit_, _, reason, stamp = order_prices(dict(bid=bid, ask=ask), RULES[2], 1, 2)
        self.assertEqual((entry, reason, stamp), (1.1, "clock", 2 * BAR_MS))
        self.assertAlmostEqual(exit_, 1.0901)

    def test_gate_only_uses_previous_signals_when_capital_restarts(self):
        original = dict(day="2020-12-31", tag="yen_buy", entry=100, exit=101, paper_move_bps=-1)
        later = dict(original, day="2021-01-05", paper_move_bps=500)
        rows = simulate([original] * 140 + [later] * 2, start_after="2020-12-31")
        self.assertFalse(rows[0]["taken"])
        self.assertTrue(rows[1]["taken"])
        self.assertEqual(rows[1]["before"], 3000)
        self.assertLessEqual(rows[1]["notional"], 3000)

    def test_monthly_funds_change_position_budget_but_do_not_count_as_returns(self):
        first = dict(day="2021-01-04", tag="yen_short", entry=100, exit=99, paper_move_bps=90, reason="clock")
        second = dict(first, day="2021-02-01")
        deposits = [("2021-01-01", 1500), ("2021-02-01", 1500), ("2021-03-01", 1500)]
        rows = simulate([first, second], deposits=deposits)
        shorts = simulate([first, second], enabled={"yen_short", "euro_short"}, deposits=deposits)
        self.assertEqual(rows, shorts)
        self.assertEqual(rows[1]["before"], 1500)
        self.assertAlmostEqual(rows[3]["before"], 3000 + rows[1]["net"])
        self.assertEqual(rows[-1]["day"], "2021-03-01")
        report = funded_summary(rows)
        self.assertEqual(report["contributions"], 4500)
        self.assertAlmostEqual(report["net"], rows[1]["net"] + rows[3]["net"])
        self.assertAlmostEqual(report["end"], 4500 + report["net"])
        chained = (rows[1]["equity"] / rows[1]["before"]) * (rows[3]["equity"] / rows[3]["before"])
        self.assertAlmostEqual(report["time_weighted_return_pct"], 100 * (chained - 1))
