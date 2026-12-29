from datetime import UTC, date, datetime, timedelta
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import TestCase
from unittest.mock import Mock

from trading_engine.gemini_ibs import Bar, DAY, MARKETS, cutoff, session_day, session_open
from trading_engine.hybrid_forward import Forward
from trading_engine.hybrid_forward_feed import Feed, Shadows
from trading_engine.hybrid_practice_broker import PracticeUnavailable


class GeminiRollTest(TestCase):
    def setUp(self):
        self.ledger = Mock()
        self.ledger.state = dict(continuous=True, slot=None, gemini_days=[], cash=3000)
        self.feed = Mock(session=1, offset=1)
        self.shadow = Mock()
        self.shadow.score.return_value = (0, .1)
        self.runner = Forward(self.ledger, None, self.feed, self.shadow, {})
        self.flat = dict(currency="USD", orders=[], trades=[])

    def test_sunday_reopen_and_dst(self):
        for day, hour in [(date(2026, 3, 9), 22), (date(2026, 11, 2), 23)]:
            opening = session_open(day)
            self.assertEqual(opening.hour, hour)
            self.assertEqual(opening.weekday(), 6)
            self.assertEqual(session_day(opening), day)
            self.assertEqual(opening - cutoff(day - DAY), timedelta(hours=1))

    def test_entry_only_at_next_reopen_then_daily_exit(self):
        day = date(2026, 12, 14)
        opening = session_open(day)
        bars = {m: {} for m in MARKETS}
        history = bars["US500"]
        for i in range(3, 24):
            history[day - DAY * i] = Bar(100, 101, 99, 99.1)
        self.feed.fresh.return_value = (int(opening.timestamp()*1000), 0, 99, 99.1)
        for stamp in (cutoff(day-DAY), opening + timedelta(minutes=2),
                      datetime(2026, 12, 14, tzinfo=UTC)):
            self.runner.gemini_entry(stamp, bars, self.flat)
            self.assertIsNone(self.ledger.state["slot"])
        self.runner.gemini_entry(opening, bars, self.flat)
        self.assertEqual(self.ledger.state["slot"]["day"], str(day))
        history[day] = Bar(99, 101, 99, 100.9)
        self.runner.gemini_risk(cutoff(day), bars, [])
        self.assertIsNotNone(self.ledger.state["slot"])
        after = session_open(day+DAY)
        self.feed.fresh.return_value = (int(after.timestamp()*1000), 0, 101, 101.1)
        self.runner.gemini_risk(after, bars, [])
        self.assertIsNone(self.ledger.state["slot"])
        self.assertEqual(self.ledger.save.call_args.kwargs["reason"], "daily_exit")
        self.assertEqual(sum(c.args[0] == "gemini_financing" for c in self.ledger.save.call_args_list), 1)

    def test_old_utc_and_unfinished_bars_cannot_advance_score(self):
        day = date(2026, 12, 14)
        with TemporaryDirectory() as tmp:
            path = Path(tmp)/"quotes.csv"
            path.write_text(f"bar,US500,{day},100,110,90,102\ncomplete,{day}\n"
                            f"ny_bar,US500,{day},100,105,90,103\n")
            feed = Feed(path)
            shadow = Shadows.__new__(Shadows)
            shadow.base_end, shadow.feed = day-DAY, feed
            shadow.base_bars, shadow.base_jpy = {"US500": {}}, {}
            feed.read()
            with self.assertRaises(PracticeUnavailable):
                shadow.ensure_day(day)
            self.assertFalse(shadow.gemini_inputs()[0]["US500"])
            with path.open("a") as stream:
                stream.write(f"ny_complete,{day}\n")
            feed.read()
            shadow.ensure_day(day)
            self.assertEqual(shadow.gemini_inputs()[0]["US500"][day].close, 103)

    def test_score_rebuilt_from_ny_history_not_utc_column(self):
        import json
        from trading_engine.gemini_ibs import load_ny_bars
        with TemporaryDirectory() as temp:
            root = Path(temp)
            (root / 'usdjpy-m5-bid-test.csv').write_text('timestamp,close\n')
            first = date(2026, 1, 1)
            dates = [first + i * DAY for i in range(61)]
            seed = root / 'ny.csv'
            seed.write_text('market,date,open,high,low,close\n' + ''.join(
                f'{m},{d},100,101,99,100\n' for m in MARKETS
                for d in (first+i*DAY for i in range(-50,62)) if d.weekday()<5))
            self.assertEqual(max(load_ny_bars(seed)['JP225']), dates[-1] + DAY)
            baseline = root / 'baseline.csv'
            baseline.write_text('date,deposit_usd,claude_only,gemini_one_position\n' + ''.join(
                f'{d},0,3000,{3000 + i*100}\n' for i,d in enumerate(dates)))
            fx = root / 'safety.json'
            from trading_engine.hybrid_forward_feed import SHORTS
            fx.write_text(json.dumps(dict(history_through_utc=str(dates[-1]),
                                         rules={tag:dict(shadow_results=[]) for tag in SHORTS})))
            shadow = Shadows(self.feed, None, root, baseline, fx, seed)
            self.feed.completed = set()
            shadow.ensure_day(dates[-1] + DAY)
            with self.assertRaises(PracticeUnavailable):
                shadow.ensure_day(dates[-1] + 2*DAY)
            self.assertEqual(shadow.score(), (0, 0))
            self.assertEqual(shadow.gemini_last, 3000)
            self.assertEqual(len(shadow.factors["gemini_one_position"]), 60)
