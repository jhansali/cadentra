import unittest
from datetime import date, timedelta

from trading_engine.claude_gemini import benchmark_curve, funded_performance, priority_schedule


class ContributionsTest(unittest.TestCase):
    def test_time_weighted_returns_exclude_contributions(self):
        first, second = date(2026, 1, 1), date(2026, 2, 1)
        yearly, summary = funded_performance(
            [(first, 4_950), (second, 5_805)], {first: 1_500, second: 1_500}
        )
        self.assertAlmostEqual(yearly[2026], -1.0)
        self.assertAlmostEqual(summary["daily_drawdown_pct"], 10.0)
        self.assertEqual(summary["total_contributed_usd"], 6_000)
        self.assertEqual(summary["net_profit_usd"], -195)

    def test_spy_waits_until_first_published_nav_to_invest_deposit(self):
        previous, weekend, pricing_day = date(2026, 1, 30), date(2026, 2, 1), date(2026, 2, 2)
        curve = benchmark_curve(
            [weekend, pricing_day], {previous: (100, 0), pricing_day: (109, 1)}, {weekend: 1_500}
        )
        self.assertEqual(curve, [(weekend, 4_500), (pricing_day, 4_800)])


class PriorityScheduleTest(unittest.TestCase):
    def test_scores_use_only_completed_days_and_warm_up_before_start(self):
        days = [date(2025, 12, 30) + timedelta(days=offset) for offset in range(4)]
        claude = list(zip(days, (1.0, 1.10, 0.75, 1.0), strict=True))
        gemini = list(zip(days, (1.0, 1.01, 1.01, 1.0), strict=True))
        reserved, rows = priority_schedule(claude, gemini, 2, set(days), days[2])
        self.assertEqual(reserved, {days[2]})
        self.assertEqual([row[3] for row in rows], ["claude", "first_available"])
        self.assertAlmostEqual(rows[0][1], 0.10)
        self.assertAlmostEqual(rows[0][2], 0.01)

    def test_ties_and_days_without_a_claude_window_leave_the_budget_unreserved(self):
        days = [date(2026, 1, 1) + timedelta(days=offset) for offset in range(3)]
        claude = list(zip(days, (1.0, 1.10, 1.0), strict=True))
        gemini = list(zip(days, (1.0, 1.0, 1.0), strict=True))
        reserved, rows = priority_schedule(claude, gemini, 1, {days[1]}, days[1])
        self.assertEqual(reserved, set())
        self.assertEqual([row[3] for row in rows], ["first_available", "claude"])


if __name__ == "__main__":
    unittest.main()
