from datetime import UTC, date, datetime, timedelta
from math import prod
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import TestCase
from unittest.mock import patch

from trading_engine.gemini_ibs import Bar
from trading_engine.gemini_ny_shadow import (
    build_session, cutoff, extend_history, paper_replay, ranking, session_day,
)


class GeminiNewYorkTest(TestCase):
    def test_roll_moves_with_new_york_daylight_saving_and_maps_sunday_to_monday(self):
        for month, day, hour in [(3, 6, 22), (3, 8, 21), (11, 1, 22)]:
            label = date(2026, month, day)
            roll = datetime(2026, month, day, hour, tzinfo=UTC)
            self.assertEqual(cutoff(label), roll)
            self.assertEqual(session_day(roll - timedelta(minutes=1)), label)
            self.assertEqual(session_day(roll), label + timedelta(days=1))

    def test_session_filters_future_minutes_and_requires_late_coverage(self):
        day = date(2026, 12, 17)
        end = cutoff(day)
        first = Bar(100, 103, 99, 102)
        last = Bar(102, 104, 101, 103)
        next_session = Bar(110, 115, 109, 114)
        rows = [(end - timedelta(hours=23), first), (end - timedelta(minutes=50), last),
                (end, next_session)]
        self.assertEqual(build_session("US500", day, rows), Bar(100, 104, 99, 103))
        with self.assertRaisesRegex(ValueError, "late-session coverage"):
            build_session("XAUUSD", day, rows)
        self.assertEqual(build_session("USDJPY", day, [(end - timedelta(minutes=5), last)]), 1 / 103)

    def test_current_utc_file_does_not_enter_rank_and_missing_input_only_stops_at_gap(self):
        seed = date(2026, 12, 16)
        through = seed + timedelta(days=1)
        with TemporaryDirectory() as temp, patch("trading_engine.gemini_ny_shadow.get_minutes") as fetch:
            newest, waiting = extend_history({}, {}, seed, through, Path(temp),
                                             datetime(2026, 12, 17, 23, tzinfo=UTC))
            self.assertEqual(newest, seed)
            self.assertIn("Waiting", waiting)
            fetch.assert_not_called()
            fetch.side_effect = OSError
            newest, waiting = extend_history({}, {}, seed, through, Path(temp),
                                             datetime(2026, 12, 18, tzinfo=UTC))
            self.assertEqual(newest, seed)
            self.assertIn("unavailable", waiting)

    def test_shadow_scores_the_last_60_factors_and_removes_deposits(self):
        first = date(2026, 8, 1)
        bars = {market: {first - timedelta(days=i): Bar(10, 12, 9, 10) for i in range(1, 24)}
                for market in ("US500", "JP225", "XAUUSD")}
        marks = [(first + timedelta(days=i), 3000 + 1500 + i) for i in range(61)]
        with TemporaryDirectory() as temp, patch("trading_engine.gemini_ny_shadow.replay",
                                                 return_value=(marks, [], {})):
            baseline = Path(temp) / "daily.csv"
            baseline.write_text("date,deposit_usd\n2026-08-01,1500\n")
            score = ranking(bars, {}, marks[-1][0], baseline=baseline)
        self.assertEqual(score["completed_days"], 60)
        self.assertEqual(score["start"], str(first + timedelta(days=1)))
        self.assertAlmostEqual(prod(row["factor"] for row in score["daily_factors"]), 4560 / 4500)

    def test_friday_launch_uses_friday_candle_to_warm_monday_entries(self):
        start = datetime(2026, 12, 18, 23, tzinfo=UTC)
        end = datetime(2026, 12, 24, 20, tzinfo=UTC)
        monday = date(2026, 12, 21)
        with patch("trading_engine.gemini_ny_shadow.replay",
                   return_value=([(monday, 3000)], [], {})) as replay:
            paper_replay({}, {}, start, end, monday)
        self.assertEqual(replay.call_args.args[2], date(2026, 12, 18))
        self.assertTrue(replay.call_args.kwargs["reserve_day"](date(2026, 12, 18)))
        self.assertFalse(replay.call_args.kwargs["reserve_day"](monday))
