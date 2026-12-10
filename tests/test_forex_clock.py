from datetime import date, time, timedelta
from importlib.util import find_spec
import unittest

if any(find_spec(name) is None for name in ("duckdb", "numpy")):
    raise unittest.SkipTest("Install requirements.txt to run forex replay tests")

import numpy as np

from trading_engine.claude_gemini import SHORTS, claude_schedule
from trading_engine.forex_clock import BAR_MS, order_prices, settlement_day, utc_ms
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

    def test_calendar_rolls_weekend_and_london_clock_tracks_dst(self):
        self.assertTrue(settlement_day(date(2025, 4, 4)))
        self.assertFalse(settlement_day(date(2025, 4, 5)))
        self.assertFalse(settlement_day(date(2025, 4, 7)))
        for day, hour in [(date(2026, 7, 1), 8), (date(2026, 12, 1), 9)]:
            self.assertEqual(utc_ms(day, time(9), "Europe/London"), utc_ms(day, time(hour), "UTC"))
            self.assertEqual(utc_ms(day, time(9, 55), "Asia/Tokyo"), utc_ms(day, time(0, 55), "UTC"))

    def test_short_exit_bar_extremes_do_not_trigger_a_stop_after_exit(self):
        stamps = np.arange(3) * BAR_MS
        bid = dict(timestamp=stamps, close=np.array([1.1, 1.1, 1.09]), open=np.array([1.1, 1.1, 1.09]))
        ask = dict(timestamp=stamps, close=bid["close"] + .0001, open=bid["open"] + .0001,
                   high=np.array([1.1002, 1.1002, 1.2]))
        entry, exit_, _, reason, stamp = order_prices(dict(bid=bid, ask=ask), SHORTS["euro_short"], 1, 2)
        self.assertEqual((entry, reason, stamp), (1.1, "clock", 2 * BAR_MS))
        self.assertAlmostEqual(exit_, 1.0901)

    def test_short_gate_updates_using_only_past_signal_outcomes(self):
        day = date(2026, 1, 5)
        first = day - timedelta(days=140)
        history = [
            dict(day=(first + timedelta(days=i)).isoformat(), tag="yen_short",
                 pair="USDJPY", entry=100, paper_move_bps=-1)
            for i in range(140)
        ]
        recovery = dict(history[-1], day=day.isoformat(), paper_move_bps=500)
        next_signal = dict(recovery, day=(day + timedelta(days=1)).isoformat())
        _, eligible = claude_schedule(history + [recovery, next_signal], first, day + timedelta(days=1))
        self.assertFalse(eligible[day])
        self.assertEqual(eligible[day + timedelta(days=1)], [next_signal])
