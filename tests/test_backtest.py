from dataclasses import replace
from datetime import date
from decimal import Decimal as D
import unittest

from trading_engine.backtest import EntryForecast, FeeSchedule, Policy, Quote, Session, replay, round_trip_cost, timestamp_ns


NS = 1_000_000_000
OPEN = timestamp_ns("2026-11-30T14:30:00Z")
CLOSE = OPEN + 23_400 * NS
SESSION = Session(date(2026, 11, 30), OPEN, CLOSE, date(2026, 12, 1), frozenset({"TEST"}))
FEES = FeeSchedule(D("0.0000206"), D("0"), D("0.000003"))


def quote(seconds, bid, ask, size=100, *, available=None, symbol="TEST"):
    event_time = OPEN + int(D(str(seconds)) * NS)
    seen = event_time if available is None else OPEN + int(D(str(available)) * NS)
    return Quote(symbol, event_time, seen, D(bid), D(ask), size, size)


class BacktestTests(unittest.TestCase):
    def test_default_replay_starts_with_three_thousand_in_settled_cash(self):
        result = replay([(SESSION, [])], Policy(), FEES)
        self.assertEqual(result["initial_equity"], D("3000"))
        self.assertEqual(result["days"][0]["settled_cash"], D("3000"))

    def test_fee_schedule_rounds_each_type_on_account_daily_totals(self):
        self.assertEqual(FEES.charge(D("99.00"), 1, 2), D("0.02"))
        self.assertEqual(FEES.charge(D("990.00"), 10, 20), D("0.04"))

    def test_round_trip_cost_includes_spread_two_slippage_legs_and_fees(self):
        market = quote(61, "100.00", "100.02")
        self.assertEqual(round_trip_cost(market, Policy(), FEES), D("0.0601"))
        self.assertEqual(round_trip_cost(market, Policy(), FEES, D(10)), D("0.12001"))
        self.assertEqual(round_trip_cost(market, Policy(), FEES, quantity=D("0.25")), D("0.030025"))

    def test_cost_gate_abstains_at_break_even_or_without_an_estimate(self):
        data = [quote(1, "99.92", "99.92"), quote(61, "100.00", "100.00")]
        policy = replace(Policy(), slippage_bps=D(0))
        for forecasts, reason in [({"below_10": EntryForecast(D(2), D(0))}, "below_cost"),
                                  ({"below_10": EntryForecast(D(10), D(11))}, "below_cost"),
                                  ({}, "missing_estimate")]:
            with self.subTest(forecasts=forecasts):
                result = replay([(SESSION, data)], policy, FEES, entry_forecasts={SESSION.day: forecasts})
                self.assertEqual(result["orders"], [])
                self.assertEqual(result["entry_cost_gate"]["counts"], {reason: 1})

    def test_cost_qualified_entry_buys_one_share_above_old_cap_and_can_exit(self):
        data = [quote(1, "149.88", "149.88"), quote(61, "150.00", "150.01"),
                quote(61.3, "149.98", "150.00"), quote(62, "149.00", "149.07"),
                quote(62.3, "149.00", "149.07")]
        result = replay([(SESSION, data)], replace(Policy(), initial_cash=D("1000")), FEES,
                        entry_forecasts={SESSION.day: {"below_10": EntryForecast(D(10), D(0))}})
        self.assertEqual([(o["side"], o["quantity"], o["status"]) for o in result["orders"]],
                         [("buy", 1, "filled"), ("sell", 1, "filled")])
        self.assertEqual(result["entry_cost_gate"]["counts"], {"passed": 1})
        approval, = result["entry_cost_gate"]["entries"]
        self.assertGreater(approval["expected_gain"], approval["estimated_cost"])

    def test_replay_fills_after_arrival_and_reports_net_costs(self):
        data = [
            quote(1, "49.90", "49.91"),
            quote(61, "50.00", "50.01"),
            quote(61.1, "49.98", "49.99"),
            quote(61.3, "49.98", "49.99"),
            quote(62, "50.14", "50.15"),
            quote(62.4, "50.14", "50.15"),
        ]
        policy = Policy()
        result = replay([(SESSION, data)], policy, FEES)
        self.assertEqual(result["round_trips"], 1)
        self.assertEqual(result["orders"][0]["remaining"], 0)
        self.assertEqual([fill["event_ns"] for fill in result["fills"]], [data[3].event_ns, data[5].event_ns])
        self.assertEqual(result, replay([(SESSION, data)], policy, FEES))
        self.assertEqual(result["net_pnl"], result["gross_fill_pnl"] - result["fees"])
        self.assertGreater(result["execution_cost_vs_mid"], 0)

    def test_repeated_quote_does_not_replenish_available_liquidity(self):
        result = replay([(SESSION, [
            quote(1, "19.90", "19.90"),
            quote(61, "20.00", "20.00"),
            quote(61.3, "19.99", "20.00", 10),
            quote(61.4, "19.94", "20.00", 10),
            quote(61.7, "19.94", "20.00", 10),
            quote(62, "20.00", "20.00", 10),
            quote(62.3, "20.00", "20.00", 10),
            quote(62.4, "20.00", "20.00", 10),
        ])], Policy(), FEES)
        self.assertEqual([(order["side"], order["status"]) for order in result["orders"]],
                         [("buy", "filled"), ("sell", "filled"), ("buy", "expired")])
        self.assertEqual([fill["quantity"] for fill in result["fills"]], [1, 1])
        self.assertTrue(result["complete"])

    def test_entry_sizes_one_share_above_or_below_the_old_cap(self):
        for starting_price, bid, ask in [("39.90", "40.00", "40.01"), ("149.80", "150.00", "150.01")]:
            with self.subTest(ask=ask):
                data = [quote(1, starting_price, starting_price), quote(61, bid, ask)]
                result = replay([(SESSION, data)], replace(Policy(), initial_cash=D("1000")), FEES)
                self.assertEqual([(order["side"], order["quantity"]) for order in result["orders"]], [("buy", 1)])

    def test_one_share_requires_settled_cash_including_fee_reserve(self):
        data = [quote(1, "149.80", "149.80"), quote(61, "150.00", "150.01")]
        policy = replace(Policy(), invested_limit=D("1"), subsector_limit=D("1"))
        for cash, allowed in [(D("150.06"), False), (D("150.07"), True)]:
            with self.subTest(cash=cash):
                result = replay([(SESSION, data)], replace(policy, initial_cash=cash), FEES)
                self.assertEqual(bool(result["orders"]), allowed)

    def test_one_share_still_requires_portfolio_and_subsector_headroom(self):
        data = [quote(1, "149.80", "149.80"), quote(61, "150.00", "150.01")]
        for field in ("invested_limit", "subsector_limit"):
            with self.subTest(limit=field):
                policy = replace(Policy(), initial_cash=D("1000"), **{field: D("0.15")})
                self.assertEqual(replay([(SESSION, data)], policy, FEES)["orders"], [])

    def test_pre_arrival_quote_delivered_late_cannot_fill(self):
        result = replay([(SESSION, [
            quote(1, "49.90", "49.91"),
            quote(61, "50.00", "50.01"),
            quote(61.1, "49.98", "49.99", available=61.4),
        ])], Policy(), FEES)
        self.assertEqual(result["fills"], [])
        self.assertEqual(result["orders"][0]["status"], "expired")

    def test_timestamp_round_trip_keeps_nanoseconds_and_offsets(self):
        self.assertEqual(timestamp_ns("2026-11-30T09:30:00.000000123-05:00"), OPEN + 123)

    def test_two_competing_entries_cannot_reserve_same_cash(self):
        universe = replace(SESSION, universe=frozenset({"TEST", "OTHER"}))
        policy = replace(Policy(), initial_cash=D("60"), invested_limit=D("1"), subsector_limit=D("1"))
        data = [quote(1, "49.90", "49.91"), quote(1, "49.90", "49.91", symbol="OTHER"),
                quote(61, "50.00", "50.01"), quote(61, "50.00", "50.01", symbol="OTHER")]
        result = replay([(universe, data)], policy, FEES)
        self.assertEqual([(o["symbol"], o["quantity"]) for o in result["orders"]], [("TEST", 1)])

    def test_sale_proceeds_are_unavailable_until_settlement(self):
        universe = replace(SESSION, universe=frozenset({"TEST", "OTHER"}))
        policy = replace(Policy(), initial_cash=D("60"), invested_limit=D("1"), subsector_limit=D("1"))
        trades = [quote(1, "49.90", "49.91"), quote(61, "50.00", "50.01"),
                  quote(61.3, "49.98", "49.99"), quote(62, "50.14", "50.15"),
                  quote(62.4, "50.14", "50.15"), quote(70, "49.90", "49.91", symbol="OTHER"),
                  quote(130, "50.00", "50.01", symbol="OTHER")]
        next_day = 86_400 * NS
        tomorrow = replace(SESSION, day=date(2026, 12, 1), settles=date(2026, 12, 2),
                           open_ns=OPEN + next_day, close_ns=CLOSE + next_day)
        tomorrow_data = [replace(q, event_ns=q.event_ns + next_day, available_ns=q.available_ns + next_day)
                         for q in trades[:5]]
        result = replay([(universe, trades), (tomorrow, tomorrow_data)], policy, FEES)
        self.assertEqual([order["symbol"] for order in result["orders"]], ["TEST"] * 4)
        self.assertEqual(result["round_trips"], 2)
        self.assertLess(result["days"][0]["settled_cash"], D("11"))

    def test_entry_cutoff_respects_the_session_close(self):
        early_close = replace(SESSION, close_ns=OPEN + 1_800 * NS)
        result = replay([(early_close, [quote(841, "49.90", "49.91"), quote(901, "50.00", "50.01")])],
                        Policy(), FEES)
        self.assertEqual(result["orders"], [])

    def test_triggered_stop_remains_active_when_first_exit_expires(self):
        result = replay([(SESSION, [
            quote(1, "49.90", "49.91"), quote(61, "50.00", "50.01"),
            quote(61.3, "49.98", "49.99"), quote(62, "49.70", "49.71"),
            quote(68, "50.02", "50.03"), quote(68.4, "50.02", "50.03"),
        ])], Policy(), FEES)
        self.assertTrue(result["complete"])
        self.assertEqual([(o["reason"], o["status"]) for o in result["orders"]],
                         [("momentum", "filled"), ("stop_loss", "expired"), ("stop_loss", "filled")])

    def test_default_exits_trigger_at_ten_basis_points_up_or_five_down(self):
        policy = replace(Policy(), slippage_bps=D(0))
        for price, reason in [("50.05", "take_profit"), ("49.975", "stop_loss")]:
            with self.subTest(reason=reason):
                data = [quote(1, "49.90", "49.90"), quote(61, "50.00", "50.00"),
                        quote(61.3, "50.00", "50.00"), quote(62, price, price), quote(62.4, price, price)]
                result = replay([(SESSION, data)], policy, FEES)
                self.assertTrue(result["complete"])
                self.assertEqual([(fill["side"], fill["reason"]) for fill in result["fills"]],
                                 [("buy", "momentum"), ("sell", reason)])


if __name__ == "__main__":
    unittest.main()
