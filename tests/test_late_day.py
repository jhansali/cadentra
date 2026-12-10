from dataclasses import replace
from datetime import date
from decimal import Decimal as D
import unittest

from trading_engine.backtest import SECOND, FeeSchedule, Policy, Quote, Session, replay, timestamp_ns
from trading_engine.late_day import LateDayReplay, TargetStopLateDayReplay, target_stop_policy
from trading_engine.rebound import IntradayReboundReplay, ReboundReplay
from trading_engine.research import CompletedMove, fit_entry_forecasts, quote_order
from trading_engine.s1_data import benchmark_windows, collect_benchmark, validate_benchmark


DAY = date(2026, 11, 27)
OPEN = timestamp_ns("2026-11-27T14:30:00Z")
CLOSE = timestamp_ns("2026-11-27T18:00:00Z")
OPENING = 30 * 60
ENTRY = 3 * 60 * 60
FLATTEN = 3 * 60 * 60 + 20 * 60
SESSION = Session(DAY, OPEN, CLOSE, date(2026, 11, 30), frozenset({"AAA", "BBB"}))


def book(second, symbol, midpoint, *, lag=0, size=100):
    event_ns = OPEN + second * SECOND
    mid = D(midpoint)
    return Quote(symbol, event_ns, event_ns + lag, mid - D("0.01"), mid + D("0.01"), size, size)


class LateDayTests(unittest.TestCase):
    def opening(self, qqq="100.20", first="101.00", second="100.50"):
        return [book(1, symbol, "100") for symbol in ("AAA", "BBB", "QQQ")] + [
            book(OPENING, "AAA", first), book(OPENING, "BBB", second), book(OPENING, "QQQ", qqq),
        ]

    def late(self, leader="101.50", *, anchor="101.40"):
        return [
            book(ENTRY - 60, "AAA", anchor),
            book(ENTRY - 2, "AAA", leader), book(ENTRY - 1, "QQQ", "100.40"),
            book(ENTRY - 1, "BBB", "102.00"), book(ENTRY + 1, "AAA", leader),
        ]

    def run_session(self, quotes, *, runner_type=LateDayReplay, policy=Policy(), **options):
        ordered = sorted(quotes, key=quote_order)
        return replay([(SESSION, ordered)], policy, FeeSchedule(D("0.0000206"), D(0), D("0.000003")),
                      runner_type=runner_type, **options)

    def test_first_opening_leader_and_scheduled_exit_on_early_close(self):
        result = self.run_session(self.opening(second="101.00") + self.late() + [
            book(ENTRY + 120, "AAA", "102.00"),
            book(ENTRY + 360, "AAA", "102.00"),
            book(FLATTEN, "AAA", "102.00"),
            book(FLATTEN + 1, "AAA", "102.00"),
        ])
        self.assertTrue(result["complete"])
        self.assertEqual(result["round_trips"], 1)
        buy, sell = result["fills"]
        self.assertEqual((buy["symbol"], buy["quantity"]), ("AAA", 1))
        self.assertEqual(buy["event_ns"], OPEN + (ENTRY + 1) * SECOND)
        self.assertEqual(result["orders"][0]["arrival_ns"], OPEN + ENTRY * SECOND + 250_000_000)
        self.assertEqual(sell["reason"], "session_close")
        self.assertEqual(sell["event_ns"], OPEN + (FLATTEN + 1) * SECOND)
        self.assertGreater(result["fees"], 0)
        self.assertLess(result["net_pnl"], result["pnl_at_fill_midpoints"])
        self.assertGreater(result["days"][0]["s1_decision"]["one_minute_return_bps"], 0)

    def test_requires_positive_one_minute_return_even_if_leader_is_ahead_of_qqq(self):
        for anchor in ("101.50", "101.65"):
            with self.subTest(anchor=anchor):
                result = self.run_session(self.opening() + self.late(anchor=anchor))
                decision = result["days"][0]["s1_decision"]
                self.assertGreater(decision["entry_lead_bps"], 0)
                self.assertLessEqual(decision["one_minute_return_bps"], 0)
                self.assertEqual(decision["entry_status"], "stock_not_up_last_minute")
                self.assertFalse(result["orders"])

    def test_minute_anchor_rejects_stale_and_late_quotes(self):
        late = [quote for quote in self.late() if quote.event_ns != OPEN + (ENTRY - 60) * SECOND]
        result = self.run_session(self.opening() + late + [
            book(ENTRY - 66, "AAA", "101.30"),
            book(ENTRY - 60, "AAA", "101.30", lag=1),
            book(ENTRY - 59, "AAA", "101.30"),
        ])
        self.assertEqual(result["days"][0]["s1_decision"]["entry_status"], "missing_one_minute_reference")
        self.assertFalse(result["orders"])

    def test_quotes_arriving_after_opening_cutoff_do_not_change_the_leader(self):
        result = self.run_session(self.opening() + self.late(leader="100.30") + [
            book(OPENING, "BBB", "115.00", lag=1),
            book(ENTRY, "AAA", "105.00", lag=1),
        ])
        decision = result["days"][0]["s1_decision"]
        self.assertEqual(decision["leader"], "AAA")
        self.assertEqual(decision["entry_status"], "lost_relative_lead")
        self.assertFalse(result["orders"])

    def test_rejects_down_opening_benchmark(self):
        result = self.run_session(self.opening(qqq="99.00") + self.late())
        self.assertEqual(result["days"][0]["s1_decision"]["opening_status"], "qqq_not_up")
        self.assertFalse(result["orders"])

    def test_rejects_invalidated_entry_benchmark(self):
        result = self.run_session(self.opening() + self.late() + [book(ENTRY, "QQQ", "100.40", size=0)])
        self.assertEqual(result["days"][0]["s1_decision"]["entry_status"], "missing_entry_qqq")
        self.assertFalse(result["orders"])

    def test_rejects_stale_entry_benchmark(self):
        late = [quote for quote in self.late() if quote.symbol != "QQQ"]
        result = self.run_session(self.opening() + late + [book(ENTRY - 6, "QQQ", "100.40")])
        self.assertEqual(result["days"][0]["s1_decision"]["entry_status"], "missing_entry_qqq")
        self.assertFalse(result["orders"])

    def test_stop_still_closes_the_position_before_flatten_time(self):
        result = self.run_session(self.opening() + self.late() + [
            book(ENTRY + 2, "AAA", "101.40"),
            book(ENTRY + 3, "AAA", "101.40"),
        ])
        self.assertEqual([fill["reason"] for fill in result["fills"]], ["late_day_relative_strength", "stop_loss"])
        self.assertTrue(result["complete"])

    def test_new_exit_profile_takes_profit_and_ignores_the_original_stop_level(self):
        result = self.run_session(self.opening() + self.late() + [
            book(ENTRY + 2, "AAA", "101.44"), book(ENTRY + 3, "AAA", "101.44"),
            book(ENTRY + 4, "AAA", "101.75"), book(ENTRY + 5, "AAA", "101.75"),
        ], runner_type=TargetStopLateDayReplay, policy=target_stop_policy(Policy()))
        self.assertTrue(result["complete"])
        self.assertEqual(result["fills"][-1]["reason"], "take_profit")
        self.assertEqual(result["fills"][-1]["event_ns"], OPEN + (ENTRY + 5) * SECOND)

    def test_new_exit_profile_stops_after_a_larger_decline(self):
        result = self.run_session(self.opening() + self.late() + [
            book(ENTRY + 2, "AAA", "101.44"), book(ENTRY + 3, "AAA", "101.44"),
            book(ENTRY + 4, "AAA", "101.34"), book(ENTRY + 5, "AAA", "101.34"),
        ], runner_type=TargetStopLateDayReplay, policy=target_stop_policy(Policy()))
        self.assertTrue(result["complete"])
        self.assertEqual(result["fills"][-1]["reason"], "stop_loss")
        self.assertEqual(result["fills"][-1]["event_ns"], OPEN + (ENTRY + 5) * SECOND)

    def test_fractional_s1_caps_entry_value_and_reconciles_partial_fills_and_fees(self):
        policy = target_stop_policy(replace(Policy(), entry_notional=D("100")))
        result = self.run_session(self.opening() + self.late()[:-1] + [
            book(ENTRY + 1, "AAA", "101.50", size=5),
            book(ENTRY + 2, "AAA", "101.50", size=5),
            book(ENTRY + 3, "AAA", "101.49", size=5),
            book(ENTRY + 4, "AAA", "101.75"), book(ENTRY + 5, "AAA", "101.75"),
        ], runner_type=TargetStopLateDayReplay, policy=policy)
        buy, sell = result["orders"]
        first, second, exit_fill = result["fills"]
        self.assertEqual(buy["quantity"], D("0.984736582"))
        self.assertLessEqual(buy["quantity"] * buy["limit"], D("100"))
        self.assertEqual(first["quantity"], D("0.5"))
        self.assertEqual(second["event_ns"], OPEN + (ENTRY + 3) * SECOND)
        self.assertEqual(first["quantity"] + second["quantity"], exit_fill["quantity"])
        self.assertEqual(exit_fill["quantity"], sell["quantity"])
        self.assertEqual(exit_fill["reason"], "take_profit")
        self.assertEqual(result["round_trips"], 1)
        self.assertTrue(result["complete"])
        self.assertEqual(result["fees"], D("0.02"))
        self.assertEqual(result["net_pnl"], exit_fill["notional"] - first["notional"] - second["notional"] - D("0.02"))

    def test_fractional_s1_reserves_cash_for_the_limit_and_fee(self):
        for cash, status in (("100", "risk_budget"), ("100.01", "submitted")):
            with self.subTest(cash=cash):
                policy = replace(Policy(), entry_notional=D("100"), initial_cash=D(cash),
                                 invested_limit=D(1), subsector_limit=D(1))
                result = self.run_session(self.opening() + self.late()[:-1], policy=policy)
                self.assertEqual(result["days"][0]["s1_decision"]["entry_status"], status)

    def test_fails_closed_without_a_cost_forecast(self):
        result = self.run_session(self.opening() + self.late(), entry_forecasts={})
        self.assertEqual(result["days"][0]["s1_decision"]["entry_status"], "missing_estimate")
        self.assertEqual(result["entry_cost_gate"]["counts"], {"missing_estimate": 1})
        self.assertFalse(result["orders"])

    def test_pools_only_past_completed_trades_for_the_s1_cost_gate(self):
        samples = [CompletedMove(OPEN - 1, D(lead), D(20), D(5)) for lead in (1, 2, 12, 16, 30)]
        same_day = CompletedMove(OPEN, D(30), D(200), D(50))
        forecasts, diagnostics = fit_entry_forecasts(samples + [same_day], [SESSION], pooled=True)
        self.assertEqual(forecasts[DAY]["all"].gross_move_bps, D(20))
        self.assertEqual(diagnostics[DAY.isoformat()]["all"]["trades"], 5)


class S1DataTests(unittest.TestCase):
    def test_fetches_only_two_benchmark_windows_relative_to_actual_close(self):
        manifest = dict(feed="sip", size_unit="shares", opening_minutes=None, sessions=[
            dict(date=DAY.isoformat(), open="2026-11-27T14:30:00Z", close="2026-11-27T18:00:00Z", files=[]),
        ])
        requests = []

        class Provider:
            def quote_pages(self, symbols, start, end, feed):
                requests.append((symbols, start, end, feed))
                yield {"QQQ": [{"t": start, "bp": "100", "ap": "100.01", "bs": 100, "as": 100}]}

        windows = benchmark_windows(manifest)
        data = collect_benchmark(Provider(), windows)
        payload = dict(feed="sip", source_manifest_sha256="source", quotes=data)
        rows = validate_benchmark(payload, windows, "source")
        self.assertEqual(len(rows[DAY.isoformat()]), 2)
        self.assertEqual(requests, [
            (["QQQ"], "2026-11-27T14:59:50+00:00", "2026-11-27T15:00:00+00:00", "sip"),
            (["QQQ"], "2026-11-27T17:29:50+00:00", "2026-11-27T17:30:00+00:00", "sip"),
        ])
        with self.assertRaisesRegex(ValueError, "do not match"):
            validate_benchmark(payload, windows, "different-source")
        data[DAY.isoformat()]["entry"][0][1] = "2026-11-27T17:30:00.000000001Z"
        with self.assertRaisesRegex(ValueError, "quote timestamp"):
            validate_benchmark(payload, windows, "source")

    def test_rebound_fetches_reference_and_entry_windows_on_the_early_close(self):
        manifest = dict(feed="sip", size_unit="shares", sessions=[
            dict(date=DAY.isoformat(), open="2026-11-27T14:30:00Z", close="2026-11-27T18:00:00Z", files=[]),
        ])
        timing = benchmark_windows(manifest, rebound=True)[DAY.isoformat()]
        self.assertEqual(timing, {
            "reference": ("2026-11-27T17:28:50+00:00", "2026-11-27T17:29:00+00:00"),
            "entry": ("2026-11-27T17:29:50+00:00", "2026-11-27T17:30:00+00:00"),
        })

    def test_intraday_qqq_windows_follow_the_half_hour_grid_through_early_close(self):
        manifest = dict(feed="sip", size_unit="shares", sessions=[
            dict(date=DAY.isoformat(), open="2026-11-27T14:30:00Z", close="2026-11-27T18:00:00Z", files=[]),
        ])
        timing = benchmark_windows(manifest, scan_minutes=30)[DAY.isoformat()]
        self.assertEqual(len(timing), 12)
        self.assertEqual(timing["reference_01"], ("2026-11-27T14:58:50+00:00", "2026-11-27T14:59:00+00:00"))
        self.assertEqual(timing["entry_01"], ("2026-11-27T14:59:50+00:00", "2026-11-27T15:00:00+00:00"))
        self.assertEqual(timing["entry_06"], ("2026-11-27T17:29:50+00:00", "2026-11-27T17:30:00+00:00"))
        fifteen = benchmark_windows(manifest, scan_minutes=15)[DAY.isoformat()]
        self.assertEqual(len(fifteen), 22)
        self.assertEqual(fifteen["entry_01"], timing["entry_01"])
        self.assertEqual(fifteen["reference_02"], ("2026-11-27T15:13:50+00:00", "2026-11-27T15:14:00+00:00"))
        self.assertEqual(fifteen["entry_02"], ("2026-11-27T15:14:50+00:00", "2026-11-27T15:15:00+00:00"))
        self.assertEqual(fifteen["entry_11"], timing["entry_06"])


class ReboundTests(unittest.TestCase):
    def confirmed(self, *, qqq="99.25", stock="101.00", minutes=range(6, 1, -1), entry=ENTRY, symbol="AAA"):
        return [
            book(1, "QQQ", "100.00"),
            book(entry - 60, "QQQ", "99.00"),
            book(entry - 1, "QQQ", qqq),
            book(entry, symbol, stock),
            *[book(entry - minute * 60, symbol, "100.50") for minute in minutes],
        ]

    def run_session(self, quotes, *, runner_type=ReboundReplay, max_entry_attempts=1, scan_minutes=30):
        policy = target_stop_policy(replace(Policy(), entry_notional=D("100"),
                                            rebound_max_entry_attempts=max_entry_attempts, rebound_scan_minutes=scan_minutes))
        fees = FeeSchedule(D("0.0000206"), D(0), D("0.000003"))
        return replay([(SESSION, sorted(quotes, key=quote_order))], policy, fees, runner_type=runner_type)

    def test_buys_with_fractional_budget_and_takes_profit_on_a_confirmed_bounce(self):
        result = self.run_session(self.confirmed() + [
            book(ENTRY + 1, "AAA", "101.00"), book(ENTRY + 2, "AAA", "101.35"),
            book(ENTRY + 3, "AAA", "101.35"),
        ])
        decision = result["days"][0]["rebound_decision"]
        self.assertTrue(decision["market_below_open"])
        self.assertGreater(decision["qqq_one_minute_return_bps"], 0)
        self.assertEqual(decision["selected_symbol"], "AAA")
        self.assertEqual(decision["stock_checks"]["AAA"]["reference_high"], D("100.50"))
        self.assertEqual(result["round_trips"], 1)
        buy, sell = result["fills"]
        self.assertLess(0, buy["quantity"])
        self.assertLess(buy["quantity"], 1)
        self.assertLessEqual(buy["notional"], 100)
        self.assertEqual(sell["reason"], "take_profit")

    def test_requires_qqq_to_be_both_down_for_the_day_and_rebounding(self):
        for qqq, status in (("98.75", "qqq_not_rebounding"), ("99.00", "qqq_not_rebounding"),
                            ("100.25", "market_not_below_open")):
            with self.subTest(qqq=qqq):
                result = self.run_session(self.confirmed(qqq=qqq))
                self.assertEqual(result["days"][0]["rebound_decision"]["entry_status"], status)
                self.assertFalse(result["orders"])

    def test_requires_a_fresh_qqq_minute_reference(self):
        quotes = [quote for quote in self.confirmed()
                  if quote.event_ns != OPEN + (ENTRY - 60) * SECOND]
        quotes.append(book(ENTRY - 60, "QQQ", "99.00", lag=1))
        result = self.run_session(quotes)
        self.assertEqual(result["days"][0]["rebound_decision"]["entry_status"], "missing_qqq_minute_reference")
        self.assertFalse(result["orders"])

    def test_touching_the_high_or_breaking_it_after_the_cutoff_does_not_enter(self):
        result = self.run_session(self.confirmed(stock="100.50") + [book(ENTRY, "AAA", "101.25", lag=1)])
        decision = result["days"][0]["rebound_decision"]
        self.assertEqual(decision["stock_checks"]["AAA"]["status"], "below_or_at_reference_high")
        self.assertFalse(result["orders"])

    def test_incomplete_stock_reference_blocks_entry(self):
        result = self.run_session(self.confirmed(minutes=(6, 5, 4, 3)))
        decision = result["days"][0]["rebound_decision"]
        self.assertEqual(decision["stock_checks"]["AAA"]["status"], "missing_reference_minutes")
        self.assertFalse(result["orders"])

    def test_intraday_rebound_can_trade_at_the_first_checkpoint(self):
        first = 30 * 60
        quotes = self.confirmed(entry=first) + [
            book(first + 1, "AAA", "101.00"),
            book(first + 2, "AAA", "101.35"),
            book(first + 3, "AAA", "101.35"),
        ]
        result = self.run_session(quotes, runner_type=IntradayReboundReplay)
        checks = result["days"][0]["rebound_checks"]
        self.assertEqual(len(checks), 6)
        self.assertEqual(checks[0]["entry_status"], "submitted")
        self.assertEqual(checks[-1]["entry_cutoff_ns"], OPEN + ENTRY * SECOND)
        self.assertEqual([fill["reason"] for fill in result["fills"]], ["intraday_rebound", "take_profit"])
        self.assertEqual(result["round_trips"], 1)
        self.assertFalse(self.run_session(quotes)["orders"])

    def test_fifteen_minute_rebound_can_trade_between_existing_checkpoints(self):
        entry = 45 * 60
        quotes = self.confirmed(entry=entry) + [
            book(entry + 1, "AAA", "101.00"), book(entry + 2, "AAA", "101.35"), book(entry + 3, "AAA", "101.35"),
        ]
        result = self.run_session(quotes, runner_type=IntradayReboundReplay, scan_minutes=15)
        checks = result["days"][0]["rebound_checks"]
        self.assertEqual(len(checks), 11)
        self.assertEqual(checks[1]["entry_cutoff_ns"], OPEN + entry * SECOND)
        self.assertEqual(checks[1]["entry_status"], "submitted")
        self.assertEqual(result["round_trips"], 1)
        self.assertFalse(self.run_session(quotes, runner_type=IntradayReboundReplay, scan_minutes=30)["orders"])

    def test_intraday_rebound_does_not_retry_an_expired_entry(self):
        quotes = self.confirmed(entry=30 * 60) + self.confirmed(entry=60 * 60)
        result = self.run_session(quotes, runner_type=IntradayReboundReplay)
        checks = result["days"][0]["rebound_checks"]
        self.assertEqual([check["entry_status"] for check in checks[:2]], ["submitted", "entry_already_attempted"])
        self.assertEqual([order["status"] for order in result["orders"]], ["expired"])
        self.assertFalse(result["fills"])

    def test_intraday_rebound_uses_an_independent_stock_reference_for_each_check(self):
        quotes = self.confirmed(entry=30 * 60, qqq="100.25") + self.confirmed(entry=60 * 60, minutes=(6, 5, 4, 3))
        result = self.run_session(quotes, runner_type=IntradayReboundReplay)
        first, second, *_ = result["days"][0]["rebound_checks"]
        self.assertEqual(first["entry_status"], "market_not_below_open")
        self.assertEqual(second["stock_checks"]["AAA"]["status"], "missing_reference_minutes")
        self.assertFalse(result["orders"])

    def test_intraday_rebound_can_reenter_after_exit_up_to_the_session_limit(self):
        quotes = []
        for entry in range(30 * 60, 121 * 60, 30 * 60):
            quotes.extend(self.confirmed(entry=entry))
            quotes.extend([book(entry + 1, "AAA", "101.00"), book(entry + 2, "AAA", "101.35"),
                           book(entry + 3, "AAA", "101.35")])
        result = self.run_session(quotes, runner_type=IntradayReboundReplay, max_entry_attempts=3)
        checks = result["days"][0]["rebound_checks"]
        self.assertEqual([check["entry_attempt"] for check in checks[:3]], [1, 2, 3])
        self.assertEqual(checks[3]["entry_status"], "entry_already_attempted")
        self.assertEqual(result["round_trips"], 3)
        self.assertEqual([fill["side"] for fill in result["fills"]], ["buy", "sell"] * 3)

    def test_intraday_rebound_blocks_concurrent_positions_even_with_room_for_more_entries(self):
        first = 30 * 60
        second = 60 * 60
        quotes = self.confirmed(entry=first) + [book(first + 1, "AAA", "101.00")]
        quotes += self.confirmed(entry=second, symbol="BBB")
        quotes += [book(second + 1, "AAA", "101.35"), book(second + 2, "AAA", "101.35")]
        result = self.run_session(quotes, runner_type=IntradayReboundReplay, max_entry_attempts=3)
        checks = result["days"][0]["rebound_checks"]
        self.assertEqual(checks[1]["entry_status"], "entry_position_or_order_open")
        self.assertEqual([fill["symbol"] for fill in result["fills"]], ["AAA", "AAA"])
        self.assertEqual(result["round_trips"], 1)
