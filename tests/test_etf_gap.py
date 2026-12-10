from decimal import Decimal as D
import unittest

from trading_engine.backtest import Quote, SECOND
from trading_engine.etf_gap import MINUTE, study_session
from trading_engine.research import quote_order


def pair(when, second_mid="50"):
    return [
        Quote(symbol, when, when, midpoint - D("0.01"), midpoint + D("0.01"), 1_000, 1_000)
        for symbol, midpoint in (("QQQ", D("100")), ("QQQM", D(second_mid)))
    ]


class ETFGapTests(unittest.TestCase):
    def test_only_persistent_cost_clearing_gaps_receive_an_arrival_and_exit_quote_check(self):
        opening = [quote for minute in range(1, 31) for quote in pair(minute * MINUTE - SECOND // 5)]
        start = 30 * MINUTE + SECOND
        brief = pair(start, "49.70") + pair(start + SECOND // 10)
        persistent = [quote for offset in (0, 200, 400, 600, 800)
                      for quote in pair(start + 2 * SECOND + offset * SECOND // 1000, "49.70")]
        after = pair(start + 3 * SECOND + SECOND // 10)
        quotes = sorted(opening + brief + persistent + after, key=quote_order)
        result = study_session(quotes, 0, start + 5 * SECOND)
        base, stress = result["base"], result["stress"]
        self.assertEqual(base["qqq_to_qqqm_scale"], D(2))
        self.assertEqual(base["gap_episodes"], 2)
        self.assertEqual(base["survived_latency"], 1)
        self.assertEqual(base["arrival_qualified_entries"], 1)
        self.assertEqual(base["markouts"][1]["priced"], 1)
        # Short QQQ at its slipped bid, buy QQQM at its slipped ask, and close
        # both at the opposite executable prices. Deduct sell and activity fees.
        self.assertEqual(base["markouts"][1]["mean_net_usd"], D("7.4185"))
        self.assertEqual(base["markouts"][5]["unavailable"], 1)
        self.assertEqual(stress["survived_latency"], 1)
        self.assertEqual(stress["arrival_qualified_entries"], 1)
        self.assertEqual(stress["markouts"][1]["priced"], 0)


if __name__ == "__main__":
    unittest.main()
