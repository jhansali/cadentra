import unittest
from datetime import date, timedelta

from trading_engine.gemini_ibs import Bar, replay


class GeminiIbsTest(unittest.TestCase):
    def setUp(self):
        self.start = date(2026, 1, 5)
        neutral = Bar(100, 101, 99, 100)
        self.bars = {self.day(i): neutral for i in range(20)}
        self.bars[self.day(20)] = Bar(100, 105, 98, 98.5)

    def day(self, offset):
        return self.start + timedelta(days=offset)

    def run_bars(self, end):
        return replay({"US500": self.bars}, {}, self.start, self.day(end))

    def test_completed_signal_fills_next_available_open_and_exits_after_two_bars(self):
        self.bars[self.day(22)] = Bar(99, 101, 98, 99)
        self.bars[self.day(24)] = Bar(100, 103, 98, 99)
        self.bars[self.day(25)] = Bar(101, 103, 100, 102)
        daily, trades, diagnostics = self.run_bars(25)

        self.assertEqual(len(trades), 1)
        trade = trades[0]
        self.assertEqual(trade.signal_day, self.day(20))
        self.assertEqual(trade.entry_day, self.day(22))
        self.assertAlmostEqual(trade.entry, 99 * 1.00006)
        self.assertEqual((trade.exit_day, trade.exit, trade.exit_reason),
                         (self.day(25), 101, "time_exit"))
        self.assertEqual(trade.bars_held, 2)
        self.assertAlmostEqual(daily[-1][1], 10_000 + trade.net_usd)
        self.assertLessEqual(diagnostics["peak_entry_leverage"], 30)

    def test_stop_fills_at_gap_open_for_existing_trade(self):
        self.bars[self.day(21)] = Bar(99, 101, 98, 99)
        self.bars[self.day(22)] = Bar(90, 92, 89, 91)
        _, trades, _ = self.run_bars(22)

        trade = trades[0]
        self.assertGreater(trade.stop, 90)
        self.assertEqual((trade.exit_day, trade.exit, trade.exit_reason),
                         (self.day(22), 90, "gap_stop"))

    def test_signal_bar_does_not_fill_and_intraday_stop_can_close_new_trade(self):
        _, before, _ = self.run_bars(20)
        self.assertFalse(before)

        self.bars[self.day(21)] = Bar(99, 100, 88, 99)
        _, trades, _ = self.run_bars(21)
        trade = trades[0]
        self.assertEqual((trade.exit_day, trade.exit, trade.exit_reason),
                         (self.day(21), trade.stop, "intraday_stop"))

    def test_intraday_stop_does_not_free_budget_before_the_daily_bar_confirms(self):
        self.bars[self.day(21)] = Bar(99, 100, 88, 99)
        occupied_on = {}

        def intraday(day, cash, occupied):
            occupied_on[day] = occupied
            return 0.0

        _, trades, _ = replay({"US500": self.bars}, {}, self.start, self.day(22),
                              single_position=True, intraday_replay=intraday)
        self.assertEqual(trades[0].exit_reason, "intraday_stop")
        self.assertTrue(occupied_on[self.day(21)])
        self.assertFalse(occupied_on[self.day(22)])

    def test_single_position_rejects_second_gemini_order_at_same_open(self):
        self.bars[self.day(21)] = Bar(99, 101, 98, 99)
        _, trades, diagnostics = replay({"US500": self.bars, "JP225": self.bars},
                                       {self.start: 1 / 100}, self.start, self.day(21),
                                       single_position=True)
        self.assertEqual([trade.market for trade in trades], ["US500"])
        self.assertEqual(diagnostics["gemini_position_skips"], 1)

    def test_planned_exit_at_open_releases_budget_for_intraday_trade(self):
        self.bars[self.day(21)] = Bar(99, 101, 98, 100)
        self.bars[self.day(22)] = Bar(101, 102, 100, 101)
        occupied_on = {}

        def intraday(day, cash, occupied):
            occupied_on[day] = occupied
            return 0.0

        _, trades, _ = replay({"US500": self.bars}, {}, self.start, self.day(22),
                              single_position=True, intraday_replay=intraday)
        self.assertEqual(trades[0].exit_reason, "ibs_exit")
        self.assertFalse(occupied_on[self.day(22)])


if __name__ == "__main__":
    unittest.main()
