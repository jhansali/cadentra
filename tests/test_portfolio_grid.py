from datetime import date
from decimal import Decimal as D
import unittest

from trading_engine.backtest import SECOND, FeeSchedule, Policy, Quote, Session, replay
from trading_engine.portfolio_grid import PortfolioGridReplay, portfolio_policy
from trading_engine.research import quote_order


TICKERS = ("AMD", "CSCO", "INTC", "MSFT", "NVDA", "ON")
DAY = date(2026, 11, 17)
SESSION = Session(DAY, 0, 390 * 60 * SECOND, date(2026, 11, 18), frozenset(TICKERS))
FEES = FeeSchedule(D("0.0000206"), D(0), D("0.000003"))


def quote(symbol, at, bid, ask):
    stamp = int(D(str(at)) * SECOND)
    return Quote(symbol, stamp, stamp, D(bid), D(ask), 1_000, 1_000)


def run(tape, active_stocks):
    return replay([(SESSION, sorted(tape, key=quote_order))], portfolio_policy(Policy(), active_stocks), FEES,
                  runner_type=PortfolioGridReplay, runner_options=dict(active_stocks=active_stocks))


class PortfolioGridTests(unittest.TestCase):
    def test_grid_comparison_uses_one_budget_and_one_cash_ledger(self):
        tape = [quote(symbol, at, bid, ask) for symbol in TICKERS for at, bid, ask in [
            (900, "99.89", "99.91"), (1700, "100.14", "100.16"), (1780, "99.69", "99.71"),
            (1800, "99.99", "100.01"), (1801, "99.33", "99.35"), (1802, "100.01", "100.03"),
        ]]
        for mode, count, cap, expected in (
            (1, 3, D(1000), {"AMD"}),
            (3, 3, D(1000), {"AMD", "CSCO", "INTC"}),
            (5, 5, D(600), {"AMD", "CSCO", "INTC", "MSFT", "NVDA"}),
        ):
            with self.subTest(mode=mode):
                result = run(tape, active_stocks=mode)
                buys = [order for order in result["orders"] if order["side"] == "buy"]
                self.assertEqual(len(buys), count)
                self.assertEqual({order["symbol"] for order in buys}, expected)
                self.assertEqual(result["round_trips"], count)
                self.assertTrue(result["complete"])
                self.assertLessEqual(sum(order["quantity"] * order["limit"] for order in buys), D(3000))
                self.assertTrue(all(order["quantity"] * order["limit"] <= cap for order in buys))
                self.assertEqual(result["days"][0]["portfolio_grid"]["peak_active_stocks"], mode)
                self.assertEqual(result["net_pnl"], sum(
                    (1 if f["side"] == "sell" else -1) * f["notional"] for f in result["fills"]
                ) - result["fees"])

    def test_rank_uses_current_cost_and_pending_cancels_keep_the_stock_slot(self):
        tape = [quote(symbol, at, bid, ask) for symbol in ("AMD", "CSCO") for at, bid, ask in [
            (900, "99.89", "99.91"), (960, "99.89", "99.91"), (1020, "99.89", "99.91"),
            (1700, "100.14", "100.16"), (1780, "99.69", "99.71"),
        ]]
        tape.extend([
            quote("AMD", 1800, "99.99", "100.01"),
            quote("CSCO", 1800, "100.00", "100.01"),
            quote("CSCO", 1859.9, "0", "0"),
            quote("AMD", 1860, "99.99", "100.01"),
            quote("AMD", 1860.2, "99.99", "100.01"),
            quote("AMD", 1920, "99.99", "100.01"),
            quote("AMD", 1921, "99.99", "100.01"),
        ])
        result = run(tape, active_stocks=1)
        buys = [o for o in result["orders"] if o["side"] == "buy"]
        self.assertEqual([(o["symbol"], o["arrival_ns"]) for o in buys],
                         [("CSCO", 1800 * SECOND + 250_000_000)] * 3
                         + [("AMD", 1920 * SECOND + 250_000_000)] * 3)
        self.assertTrue(all(o["status"] == "invalid_quote" for o in buys[:3]))
        self.assertEqual(result["days"][0]["portfolio_grid"]["peak_active_stocks"], 1)
