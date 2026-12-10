from dataclasses import replace
from datetime import date
from decimal import Decimal as D
import unittest

from trading_engine.backtest import SECOND, FeeSchedule, Policy, Quote, Session, replay, timestamp_ns
from trading_engine.late_day import target_stop_policy
from trading_engine.rebound import MINUTE
from trading_engine.research import quote_order
from trading_engine.vwap import MinuteBar, VWAPPullbackReplay, running_vwap
from trading_engine.vwap_data import collect_bars, validate_bars


DAY = date(2026, 11, 27)
OPEN = timestamp_ns("2026-11-27T14:30:00Z")
CLOSE = timestamp_ns("2026-11-27T18:00:00Z")
ENTRY = 30 * 60
SESSION = Session(DAY, OPEN, CLOSE, date(2026, 11, 30), frozenset({"AAA"}))


def book(second, symbol, midpoint):
    event_ns = OPEN + second * SECOND
    mid = D(midpoint)
    return Quote(symbol, event_ns, event_ns, mid - D("0.01"), mid + D("0.01"), 100, 100)


class VWAPPullbackTests(unittest.TestCase):
    def setUp(self):
        self.bars = [MinuteBar(OPEN + index * MINUTE, D("101"), 100) for index in range(29)]
        self.policy = target_stop_policy(replace(Policy(), entry_notional=D("100"),
                                                 rebound_scan_minutes=15, rebound_max_entry_attempts=3))
        self.fees = FeeSchedule(D("0.0000206"), D(0), D("0.000003"))

    def run_session(self, *, qqq="100.40", reference="100.96", stock="101.02", extra=()):
        quotes = [
            book(1, "AAA", "100"), book(1, "QQQ", "100"),
            book(ENTRY - 60, "AAA", reference), book(ENTRY - 1, "QQQ", qqq), book(ENTRY, "AAA", stock),
            *extra,
        ]
        return replay([(SESSION, sorted(quotes, key=quote_order))], self.policy, self.fees,
                      runner_type=VWAPPullbackReplay, runner_options={"minute_bars_by_day": {
                          DAY.isoformat(): {"AAA": self.bars},
                      }})

    def test_confirmed_reclaim_fills_fractionally_and_ignores_just_closed_bar(self):
        self.bars.append(MinuteBar(OPEN + 29 * MINUTE, D("105"), 100_000))
        result = self.run_session(extra=[
            book(ENTRY + 1, "AAA", "101.02"), book(ENTRY + 2, "AAA", "101.30"),
            book(ENTRY + 3, "AAA", "101.30"),
        ])
        check = result["days"][0]["vwap_checks"][0]
        self.assertEqual(check["entry_status"], "submitted")
        self.assertEqual(check["stock_checks"]["AAA"]["entry_vwap"], D("101"))
        buy, sell = result["fills"]
        self.assertEqual(buy["event_ns"], OPEN + (ENTRY + 1) * SECOND)
        self.assertLess(buy["quantity"], 1)
        self.assertLessEqual(buy["notional"], D("100"))
        self.assertEqual(sell["reason"], "take_profit")
        self.assertTrue(result["complete"])

    def test_qqq_not_up_blocks_entry(self):
        result = self.run_session(qqq="100.00")
        self.assertEqual(result["days"][0]["vwap_checks"][0]["entry_status"], "market_not_above_open")
        self.assertFalse(result["orders"])

    def test_requires_qqq_outperformance_and_a_cross_from_below(self):
        for kwargs, status in (
            ({"qqq": "101.10"}, "not_outperforming_qqq"),
            ({"reference": "101.01"}, "no_upward_vwap_cross"),
            ({"stock": "101.00"}, "no_upward_vwap_cross"),
        ):
            with self.subTest(status=status, kwargs=kwargs):
                result = self.run_session(**kwargs)
                check = result["days"][0]["vwap_checks"][0]
                self.assertEqual(check["stock_checks"]["AAA"]["status"], status)
                self.assertFalse(result["orders"])

    def test_missing_historical_minute_blocks_the_signal(self):
        self.bars.pop(10)
        result = self.run_session()
        check = result["days"][0]["vwap_checks"][0]
        self.assertEqual(check["stock_checks"]["AAA"]["status"], "missing_completed_minute_bars")
        self.assertFalse(result["orders"])

    def test_vwap_weights_by_volume_and_stops_at_a_gap(self):
        bars = [MinuteBar(OPEN, D(100), 10), MinuteBar(OPEN + MINUTE, D(102), 30),
                MinuteBar(OPEN + 3 * MINUTE, D(120), 100)]
        self.assertEqual(running_vwap(bars, OPEN), [D(100), D("101.5")])


class VWAPDataTests(unittest.TestCase):
    def test_download_uses_the_saved_session_and_validation_rejects_a_duplicate(self):
        calls = []

        class Provider:
            def minute_bar_pages(self, symbols, start, end, feed):
                calls.append((symbols, start, end, feed))
                yield {"AAA": [{"t": start, "vw": D("100.25"), "v": 200}]}

        manifest = {"sessions": [{"date": DAY.isoformat(), "open": "2026-11-27T14:30:00+00:00",
                                  "close": "2026-11-27T18:00:00+00:00", "universe": ["AAA"]}]}
        raw = collect_bars(Provider(), manifest)
        payload = dict(source_manifest_sha256="saved", feed="sip", timeframe="1Min", adjustment="raw", bars=raw)
        bars = validate_bars(payload, manifest, "saved")
        self.assertEqual(calls, [(["AAA"], "2026-11-27T14:30:00+00:00", "2026-11-27T17:59:00+00:00", "sip")])
        self.assertEqual(bars[DAY.isoformat()]["AAA"], [MinuteBar(OPEN, D("100.25"), 200)])
        raw[DAY.isoformat()]["AAA"].append(raw[DAY.isoformat()]["AAA"][0])
        with self.assertRaisesRegex(ValueError, "Invalid VWAP minute bar"):
            validate_bars(payload, manifest, "saved")
