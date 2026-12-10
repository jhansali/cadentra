from decimal import Decimal as D
import unittest

from trading_engine.backtest import SECOND, Quote
from trading_engine.qqq_lead_lag import qqq_signals, study_symbol


def quote(symbol, at, bid, ask, size=1000):
    when = int(D(str(at)) * SECOND)
    return Quote(symbol, when, when, D(bid), D(ask), size, size)


class QQQLeadLagTests(unittest.TestCase):
    def test_signal_detects_upward_crossings_and_suppresses_nearby_repeats(self):
        quotes = [
            quote("QQQ", 0, "99.99", "100.01"),
            quote("QQQ", 1, "100.05", "100.07"),
            quote("QQQ", 2, "99.99", "100.01"),
            quote("QQQ", 3, "100.05", "100.07"),
            quote("QQQ", 39, "99.99", "100.01"),
            quote("QQQ", 40, "100.05", "100.07"),
        ]
        self.assertEqual(qqq_signals(quotes, 0, 75 * SECOND), [SECOND, 40 * SECOND])

    def test_latency_and_size_gate_realizable_pnl_separately_from_midpoint_response(self):
        quotes = [
            quote("CSCO", 10, "99.99", "100.01"),
            quote("CSCO", 10.3, "99.99", "100.01"),
            quote("CSCO", 10.85, "100.19", "100.21"),
            quote("CSCO", 11, "100.14", "100.16"),
            quote("CSCO", 11.55, "100.15", "100.17"),
            quote("CSCO", 11.551, "101.00", "101.02"),
            quote("CSCO", 15.55, "100.18", "100.20", size=1),
            quote("CSCO", 40.55, "100.18", "100.20"),
        ]
        result = study_symbol(quotes, [10 * SECOND], 0)
        self.assertEqual(result["price_response"][1]["mean_bps"], D(15))
        base = result["execution"]["base"]
        self.assertEqual(base["entries"], 1)
        self.assertEqual(base["horizons"][1]["profitable"], 1)
        self.assertEqual(base["horizons"][1]["mean_net_usd"].quantize(D(".01")), D("1.16"))
        self.assertEqual(base["horizons"][5]["exits_unpriced"], 1)
        self.assertEqual(base["horizons"][30]["priced"], 1)
        self.assertEqual(result["execution"]["stress"]["entries"], 0)

    def test_bid_uses_a_fixed_limit_and_waits_at_most_500_ms_after_arrival(self):
        quotes = [
            quote("CSCO", 10, "99.99", "100.01"),
            quote("CSCO", 10.25, "99.94", "99.98"),
            quote("CSCO", 10.3, "99.99", "100.01"),
            quote("CSCO", 10.65, "99.97", "99.99"),
            quote("CSCO", 10.8, "99.95", "99.98"),
            quote("CSCO", 11.351, "99.93", "99.96"),
            quote("CSCO", 11.55, "99.80", "99.82"),
            quote("CSCO", 12.05, "100.15", "100.17"),
            quote("CSCO", 16.05, "100.16", "100.18"),
            quote("CSCO", 41.05, "100.17", "100.19"),
        ]
        original = study_symbol(quotes, [10 * SECOND], 0)
        result = study_symbol(quotes, [10 * SECOND], 0, compare_bid=True)
        self.assertEqual(result["execution"], original["execution"])
        base = result["bid_limit_execution"]["base"]
        self.assertEqual((base["attempts"], base["entries"]), (1, 1))
        self.assertEqual(result["bid_limit_execution"]["stress"]["entries"], 0)
        self.assertEqual(result["execution"]["base"]["horizons"][1]["profitable"], 0)
        for seconds in (1, 5, 30):
            row = base["horizons"][seconds]
            self.assertEqual(row["profitable"], 1)
            self.assertEqual(
                row["sum_net_usd"],
                row["sum_quote_midpoint_pnl_usd"] - row["sum_spread_usd"]
                - row["sum_slippage_usd"] - row["sum_fees_usd"],
            )

    def test_bid_exit_can_overlap_next_signals_checkpoints_but_cannot_cross_close(self):
        quotes = [
            quote("CSCO", 10, "99.99", "100.01"),
            quote("CSCO", 11.35, "99.94", "99.96"),
            quote("CSCO", 42, "99.99", "100.01"),
            quote("CSCO", 42.1, "100.15", "100.17"),
        ]
        open_result = study_symbol(quotes, [10 * SECOND, 42 * SECOND], 0, compare_bid=True)
        stress = open_result["bid_limit_execution"]["stress"]
        self.assertEqual(stress["horizons"][30]["profitable"], 1)
        closed_result = study_symbol(quotes, [10 * SECOND], 0, compare_bid=True, closed=42 * SECOND)
        stress = closed_result["bid_limit_execution"]["stress"]
        self.assertEqual(stress["horizons"][30]["exits_unpriced"], 1)
