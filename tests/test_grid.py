from dataclasses import replace
from datetime import date
from decimal import Decimal as D
import unittest

from trading_engine.backtest import SECOND, FeeSchedule, Policy, Quote, Session, replay
from trading_engine.grid import GridReplay, ShortGridReplay, grid_policy


SYMBOL = "CSCO"
OPEN = 0
ANCHOR = 30 * 60
SESSION = Session(date(2026, 11, 17), OPEN, 390 * 60 * SECOND, date(2026, 11, 18), frozenset({SYMBOL}))
FEES = FeeSchedule(D("0.0000206"), D(0), D("0.000003"))


def quote(second, bid, ask, size=1000, *, lag_ms=0):
    stamp = int(D(str(second)) * SECOND)
    return Quote(SYMBOL, stamp, stamp + lag_ms * 1_000_000, D(bid), D(ask), size, size)


def run(tape, rising=False, **options):
    return replay([(SESSION, tape)], grid_policy(Policy()), FEES, runner_type=GridReplay,
                  runner_options={"rising": rising, **options})


class GridTests(unittest.TestCase):
    def test_reserves_three_rungs_and_closes_each_at_its_own_target(self):
        result = run([
            quote(ANCHOR, "99.99", "100.01"),
            quote(ANCHOR + 1, "99.73", "99.75"),
            quote(ANCHOR + 2, "99.53", "99.55"),
            quote(ANCHOR + 3, "99.33", "99.35"),
            quote(ANCHOR + 4, "100.01", "100.03"),
        ])
        initial = result["orders"][:3]
        self.assertEqual([o["limit"] for o in initial], [D("99.80"), D("99.60"), D("99.40")])
        self.assertTrue(all(o["limit"] * o["quantity"] <= 1000 for o in initial))
        self.assertLessEqual(sum(o["limit"] * o["quantity"] for o in initial), 3000)
        self.assertEqual(result["round_trips"], 3)
        self.assertTrue(result["complete"])

        buys = {f["lot"]: f for f in result["fills"] if f["side"] == "buy"}
        for fill in result["fills"]:
            if fill["side"] == "sell":
                self.assertGreaterEqual(fill["price"] - buys[fill["lot"]]["price"], D("0.20"))

    def test_filters_falling_entries_but_models_fills_before_cancel_ack(self):
        tape = [
            quote(ANCHOR - 60, "99.89", "99.91"),
            quote(ANCHOR, "99.99", "100.01"),
            quote(ANCHOR + 1, "99.69", "99.71"),
            quote(ANCHOR + 1.5, "99.53", "99.55"),
            quote(ANCHOR + 2, "100.00", "100.02"),
        ]
        control, filtered = run(tape), run(tape, rising=True)
        self.assertEqual(control["round_trips"], 2)
        self.assertEqual(filtered["round_trips"], 1)
        self.assertEqual([f["side"] for f in filtered["fills"]], ["buy", "sell"])

    def test_five_minute_hold_replaces_the_target_and_exits_after_latency(self):
        result = run([
            quote(ANCHOR, "99.99", "100.01"),
            quote(ANCHOR + 1, "99.73", "99.75"),
            quote(ANCHOR + 301, "99.74", "99.76"),
            quote(ANCHOR + 301.3, "99.74", "99.76"),
            quote(ANCHOR + 301.7, "99.74", "99.76"),
        ])
        self.assertEqual(result["round_trips"], 1)
        self.assertEqual(result["fills"][-1]["reason"], "time_limit")
        self.assertEqual(result["fills"][-1]["event_ns"], (ANCHOR + 301) * SECOND + 700_000_000)

    def test_rungs_share_liquidity_and_target_only_the_confirmed_partial_quantity(self):
        result = run([
            quote(ANCHOR, "99.99", "100.01"),
            quote(ANCHOR + 1, "99.53", "99.55", size=150),
            quote(ANCHOR + 2, "100.01", "100.03"),
            quote(ANCHOR + 3, "100.01", "100.03"),
        ])
        buys = [f for f in result["fills"] if f["side"] == "buy"]
        self.assertEqual([f["lot"] for f in buys], ["1", "2"])
        self.assertEqual(sum(f["quantity"] for f in buys), 15)
        self.assertEqual(result["orders"][1]["status"], "partial_buy_remainder")
        second_exit = next(f for f in result["fills"] if f["lot"] == "2" and f["side"] == "sell")
        self.assertEqual(second_exit["quantity"], buys[1]["quantity"])
        self.assertTrue(result["complete"])

    def test_range_filter_uses_only_the_previous_fifteen_minutes_and_blocks_directional_moves(self):
        tail = [
            quote(ANCHOR - 100, "100.14", "100.16"),
            quote(ANCHOR - 20, "99.69", "99.71"),
            quote(ANCHOR, "99.99", "100.01"),
        ]
        sideways = [quote(ANCHOR - 900, "99.89", "99.91"), *tail]
        directional = [quote(ANCHOR - 900, "99.49", "99.51"), *tail]
        stale = [quote(ANCHOR - 906, "99.89", "99.91"), *tail]
        self.assertEqual(len(run(sideways, range_filter=True)["orders"]), 3)
        self.assertFalse(run(directional, range_filter=True)["orders"])
        self.assertFalse(run(stale, range_filter=True)["orders"])
        self.assertEqual(len(run(directional)["orders"]), 3)

    def test_ten_minute_range_grid_keeps_target_alive_after_the_five_minute_exit(self):
        tape = [
            quote(ANCHOR - 900, "99.89", "99.91"),
            quote(ANCHOR - 100, "100.14", "100.16"),
            quote(ANCHOR - 20, "99.69", "99.71"),
            quote(ANCHOR, "99.99", "100.01"),
            quote(ANCHOR + 1, "99.73", "99.75"),
            quote(ANCHOR + 301, "99.74", "99.76"),
            quote(ANCHOR + 301.3, "99.74", "99.76"),
            quote(ANCHOR + 301.7, "99.74", "99.76"),
            quote(ANCHOR + 481, "100.01", "100.03"),
        ]
        for seconds, reason in ((300, "time_limit"), (600, "take_profit")):
            with self.subTest(seconds=seconds):
                policy = grid_policy(Policy(), hold_seconds=seconds)
                result = replay([(SESSION, tape)], policy, FEES, runner_type=GridReplay,
                                runner_options={"rising": False, "range_filter": True})
                self.assertTrue(result["complete"])
                self.assertEqual(result["round_trips"], 1)
                self.assertEqual(result["fills"][-1]["reason"], reason)

    def test_percentage_target_uses_actual_entry_vwap_and_keeps_dollar_grid_spacing(self):
        tape = [
            quote(ANCHOR - 900, "49.89", "49.91"),
            quote(ANCHOR - 100, "50.14", "50.16"),
            quote(ANCHOR - 20, "49.69", "49.71"),
            quote(ANCHOR, "50.00", "50.01"),
            quote(ANCHOR + 1, "49.74", "49.75"),
            quote(ANCHOR + 2, "49.88", "49.90"),
            quote(ANCHOR + 3, "50.01", "50.03"),
        ]
        for target_return, sell_limit, exit_second in (
            (None, D("49.96"), 3),
            (D("0.002"), D("49.86"), 2),
        ):
            with self.subTest(target_return=target_return):
                result = run(tape, range_filter=True, target_return=target_return)
                self.assertTrue(result["complete"])
                self.assertEqual([o["limit"] for o in result["orders"][:3]], [D("49.80"), D("49.60"), D("49.40")])
                self.assertEqual(result["days"][0]["grid"]["floor"], D("49.20"))
                self.assertEqual(result["orders"][3]["limit"], sell_limit)
                self.assertEqual(result["fills"][-1]["event_ns"], (ANCHOR + exit_second) * SECOND)

    def test_per_lot_stop_waits_for_target_cancel_and_uses_executable_bid(self):
        tape = [
            quote(ANCHOR, "99.99", "100.01"),
            quote(ANCHOR + 1, "99.73", "99.75"),
            quote(ANCHOR + 2, "99.55", "99.61"),
            quote(ANCHOR + 2.3, "99.55", "99.61"),
            quote(ANCHOR + 2.7, "99.55", "99.61"),
            quote(ANCHOR + 3, "100.01", "100.03"),
        ]
        control, stopped = run(tape), run(tape, lot_stop=True)
        self.assertEqual(control["fills"][-1]["reason"], "take_profit")
        self.assertEqual(stopped["fills"][-1]["reason"], "lot_stop")
        self.assertEqual(stopped["fills"][-1]["event_ns"], (ANCHOR + 2) * SECOND + 700_000_000)
        self.assertEqual(stopped["fills"][-1]["quantity"], stopped["fills"][0]["quantity"])
        self.assertTrue(stopped["complete"])


class ShortGridTests(unittest.TestCase):
    def short_run(self, tape, apr=D("0.05")):
        policy = replace(grid_policy(Policy()), reuse_sale_proceeds=False)
        return replay([(SESSION, tape)], policy, FEES, runner_type=ShortGridReplay,
                      runner_options={"borrow_apr": apr})

    def test_short_grid_uses_whole_shares_and_charges_one_daily_borrow_fee(self):
        tape = [
            quote(ANCHOR - 60, "100.79", "100.81"),
            quote(ANCHOR, "99.99", "100.01"),
            quote(ANCHOR + 1, "100.23", "100.25"),
            quote(ANCHOR + 2, "100.43", "100.45"),
            quote(ANCHOR + 3, "100.63", "100.65"),
            quote(ANCHOR + 4, "99.97", "99.99"),
        ]
        result = self.short_run(tape)
        self.assertEqual([o["limit"] for o in result["orders"][:3]], [D("100.20"), D("100.40"), D("100.60")])
        entries = [f for f in result["fills"] if f["side"] == "sell"]
        self.assertEqual([f["quantity"] for f in entries], [9, 9, 9])
        self.assertTrue(all(f["notional"] <= 1000 for f in entries))
        self.assertEqual(result["round_trips"], 3)
        self.assertTrue(result["complete"])
        self.assertEqual(result["days"][0]["borrow_cost"], D("1.40"))
        self.assertEqual(result["days"][0]["trading_fees"], D("0.07"))
        self.assertEqual(result["days"][0]["restricted_short_proceeds"], D(0))
        self.assertEqual(result["net_pnl"], result["gross_fill_pnl"] - D("1.47"))
        self.assertEqual(result["gross_fill_pnl"], sum(
            (1 if f["side"] == "sell" else -1) * f["notional"] for f in result["fills"]
        ))

    def test_rising_midpoint_submits_no_shorts(self):
        result = self.short_run([
            quote(ANCHOR - 60, "99.89", "99.91"),
            quote(ANCHOR, "99.99", "100.01"),
            quote(ANCHOR + 1, "100.23", "100.25"),
        ])
        self.assertFalse(result["orders"])
        self.assertEqual(result["fees"], D(0))

    def test_open_short_proceeds_stay_restricted_and_mark_uses_the_cover_ask(self):
        result = self.short_run([
            quote(ANCHOR - 60, "100.79", "100.81"),
            quote(ANCHOR, "99.99", "100.01"),
            quote(ANCHOR + 1, "100.23", "100.25"),
        ])
        self.assertFalse(result["complete"])
        sell = result["fills"][0]
        day = result["days"][0]
        self.assertEqual(day["restricted_short_proceeds"], sell["notional"])
        self.assertEqual(day["settled_cash"], D(3000) - result["fees"])
        self.assertEqual(result["net_pnl"], (sell["price"] - D("100.25")) * sell["quantity"] - result["fees"])

    def test_five_minute_short_hold_replaces_the_cover_target(self):
        result = self.short_run([
            quote(ANCHOR - 60, "100.79", "100.81"),
            quote(ANCHOR, "99.99", "100.01"),
            quote(ANCHOR + 1, "100.23", "100.25"),
            quote(ANCHOR + 301, "100.23", "100.25"),
            quote(ANCHOR + 301.3, "100.23", "100.25"),
            quote(ANCHOR + 301.7, "100.23", "100.25"),
        ], apr=D("0.20"))
        self.assertEqual(result["round_trips"], 1)
        self.assertEqual([f["side"] for f in result["fills"]], ["sell", "buy"])
        cover = result["fills"][-1]
        self.assertEqual(cover["reason"], "time_limit")
        self.assertEqual(cover["event_ns"], (ANCHOR + 301) * SECOND + 700_000_000)
        self.assertEqual(result["days"][0]["borrow_cost"], D("5.57"))
