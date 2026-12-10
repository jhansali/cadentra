from importlib.util import find_spec
import json
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest

if any(find_spec(package) is None for package in ("duckdb", "numpy", "pyarrow")):
    raise unittest.SkipTest("Install requirements-scalping.txt to run the tick research tests")

import numpy as np

from trading_engine.backtest import SECOND
from trading_engine.scalp_data import fetch
from trading_engine.scalp_features import Tape, features
from trading_engine.scalp_market_maker import MarketMaker
from trading_engine.scalp_signals import Scenario, Signal
from trading_engine.scalp_replay import Replay, passive_fill

CONFIG = json.loads(Path("config/scalping.json").read_text())


def fixture():
    ns = np.arange(0, 240 * SECOND, SECOND // 10, dtype=np.int64)
    bid = np.full(len(ns), 99.99)
    bid[ns >= 104 * SECOND] = 100.28
    q = dict(ns=ns, bid=bid, ask=bid + .02, bs=np.full(len(ns), 100), az=np.full(len(ns), 100),
             valid=np.ones(len(ns), dtype=bool))
    t = dict(ns=ns, size=np.full(len(ns), 100.), price=bid - .01)
    f = features(q, t, 240)
    f["relative"] = np.zeros(240)
    return Tape(q, t, f, {})


class TickTests(unittest.TestCase):
    def test_two_sided_quotes_fill_independently_and_reconcile_spread(self):
        tape = fixture()
        tape.q["bid"][:] = 99.95
        tape.q["ask"][:] = 100.05
        tape.t["price"][:] = 100.00
        tape.t["price"][1003] = 99.94
        tape.t["price"][1005] = 100.06
        replay = MarketMaker(dict(QQQ=tape, INTC=tape), CONFIG, Scenario(queue=0), 3000)
        replay.post("INTC", (0.08, 99.95, 100.05, 1, 0.02, 0), 100 * SECOND)
        replay.advance(101 * SECOND)
        self.assertEqual([o["status"] for o in replay.orders], ["filled", "filled"])
        self.assertAlmostEqual(replay.trades[0]["net"], .08)
        self.assertEqual(replay.trades[0]["passive_quantity"], 1)
        self.assertFalse(replay.live)

    def test_sell_first_unwinds_after_cancel_latency(self):
        tape = fixture()
        tape.q["bid"][:] = 99.95
        tape.q["ask"][:] = 100.05
        tape.t["price"][:] = 100.00
        tape.t["price"][1053] = 100.06  # After cancellation has been requested.
        replay = MarketMaker(dict(QQQ=tape, INTC=tape), CONFIG, Scenario(queue=0), 3000)
        replay.post("INTC", (0.08, 99.95, 100.05, 1, 0.02, 0), 100 * SECOND)
        replay.advance(107 * SECOND)
        self.assertEqual([o["status"] for o in replay.orders], ["cancelled", "filled", "filled"])
        self.assertEqual(replay.orders[-1]["side"], 1)
        self.assertEqual(replay.trades[0]["reason"], "unwind")
        self.assertAlmostEqual(replay.trades[0]["net"], -.030005)
        self.assertFalse(replay.live)

    def test_opposite_wait_starts_at_fill_and_keeps_original_limit(self):
        tape = fixture()
        tape.q["bid"][:] = 99.95
        tape.q["ask"][:] = 100.05
        tape.t["price"][:] = 100.00
        tape.t["price"][1003] = 99.94
        tape.t["price"][1299] = 100.05  # A touch alone does not fill.
        tape.t["price"][1304] = 100.06  # After the new cancel request, during its latency.
        for wait in (0, 30):
            replay = MarketMaker(dict(QQQ=tape, INTC=tape), CONFIG, Scenario(queue=0), 3000,
                                 opposite_wait_seconds=wait)
            replay.post("INTC", (0.08, 99.95, 100.05, 1, 0.02, 0), 100 * SECOND)
            replay.advance(106 * SECOND)
            if not wait:
                self.assertEqual(replay.trades[0]["reason"], "unwind")
                continue
            self.assertTrue(replay.live["INTC"].buy_reserve > 0)
            self.assertEqual(replay.orders[1]["status"], "resting")
            self.assertEqual(replay.orders[1]["request_cancel"], 130 * SECOND + SECOND * 3 // 10)
            replay.advance(131 * SECOND)
            self.assertEqual(replay.trades[0]["reason"], "passive_pair")
            self.assertEqual(replay.orders[1]["fill_time"], tape.t["ns"][1304])
            self.assertAlmostEqual(replay.trades[0]["net"], .08)

    def test_first_fill_during_pending_cancel_does_not_rescind_cancel(self):
        tape = fixture()
        tape.q["bid"][:] = 99.95
        tape.q["ask"][:] = 100.05
        tape.t["price"][:] = 100.00
        tape.t["price"][1053] = 99.94
        tape.t["price"][1100] = 100.06
        replay = MarketMaker(dict(QQQ=tape, INTC=tape), CONFIG, Scenario(queue=0), 3000,
                             opposite_wait_seconds=30)
        replay.post("INTC", (0.08, 99.95, 100.05, 1, 0.02, 0), 100 * SECOND)
        replay.advance(111 * SECOND)
        self.assertFalse(replay.trades[0]["extended"])
        self.assertEqual(replay.trades[0]["reason"], "unwind")
        self.assertFalse(replay.live)

    def test_extended_opposite_partial_mismatch_unwinds_only_residual(self):
        tape = fixture()
        tape.q["bid"][:] = 98.95
        tape.q["ask"][:] = 99.05
        tape.t["price"][:] = 99.00
        tape.t["price"][1003] = 98.94
        tape.t["size"][1003] = 10
        tape.t["price"][1110] = 99.06
        replay = MarketMaker(dict(QQQ=tape, INTC=tape), CONFIG, Scenario(queue=0), 3000,
                             opposite_wait_seconds=30)
        replay.post("INTC", (0.18, 98.95, 99.05, 2, 0.02, 0), 100 * SECOND)
        replay.advance(112 * SECOND)
        self.assertEqual([o["side"] for o in replay.orders], [1, -1, 1])
        self.assertEqual([o.get("quantity") for o in replay.orders[:2]], [1, 2])
        self.assertEqual(replay.orders[2]["requested"], 1)
        self.assertEqual(replay.trades[0]["passive_quantity"], 1)
        self.assertFalse(replay.live)

    def test_pair_reserves_buy_cash_and_short_collateral_together(self):
        tape = fixture()
        engine = MarketMaker(dict(QQQ=tape, INTC=tape), dict(CONFIG, gross=150), Scenario(), 3000)
        engine.post("INTC", (0.08, 99.95, 100.05, 1, 0.02, 0), 100 * SECOND)
        self.assertFalse(engine.orders)
        self.assertEqual(engine.denied["exposure_or_slot"], 1)

    def test_download_recovers_committed_page(self):
        class Client:
            fails = True
            def get(self, host, path, **args):
                last = bool(args.get("page_token"))
                if last and self.fails:
                    raise OSError("interrupted")
                tick = dict(t="2026-12-01T14:30:00.00000000" + ("2" if last else "1") + "Z",
                            p=12, s=3, i=int(last), x="Q")
                return dict(trades={"INTC": [tick]}, next_page_token=None if last else "next")
        s = dict(date="2026-12-01", open="2026-12-01T14:30:00Z", close="2026-12-01T21:00:00Z")
        with TemporaryDirectory() as d:
            c = Client()
            with self.assertRaises(OSError):
                fetch(c, Path(d), s, "INTC", "trades")
            c.fails = False
            result = fetch(c, Path(d), s, "INTC", "trades")
            self.assertEqual(result["count"], 2)
            self.assertEqual(result["last"] - result["first"], 1)
            self.assertEqual(fetch(c, Path(d), s, "INTC", "trades"), result)

    def test_features_cannot_use_later_ticks(self):
        tape = fixture()
        tape.t["price"][1001:] *= 2
        tape.q["bid"][1001:] *= 2
        updated = features(tape.q, tape.t, 240)
        for name in updated:
            np.testing.assert_allclose(updated[name][:101], tape.f[name][:101], equal_nan=True)

    def test_passive_print_requires_trade_through_queue_and_arrival(self):
        tape = fixture()
        tape.t["price"][:] = 99.99
        begin = 100 * SECOND
        end = 101 * SECOND
        args = (tape, 1, 99.99, 2, begin, end, Scenario())
        self.assertIsNone(passive_fill(*args))
        tape.t["price"][[999, 1000, 1010]] = 99.98
        self.assertIsNone(passive_fill(*args))
        tape.t["price"][1001:1005] = 99.98
        fill = passive_fill(*args)
        self.assertGreater(fill[0], begin)
        self.assertLessEqual(fill[1], 2)

    def test_shared_budget_duplicate_and_short_gate(self):
        tape = fixture()
        day = dict.fromkeys(["QQQ","INTC","AMD"], tape)
        signal = Signal(100, "INTC", "A", 1, "sideways", 20, 12)
        second = Signal(100, "AMD", "A", 1, "sideways", 20, 12)
        config = dict(CONFIG, gross=210, size=200)
        engine = Replay(day, config, Scenario())
        result = engine.run([signal, signal, second])
        self.assertEqual(len(result["trades"]), 1)
        self.assertTrue(result["complete"])
        self.assertGreater(result["trades"][0]["net"], 0)
        self.assertLessEqual(result["peak_reserved"], 210)
        self.assertEqual(result, Replay(day, config, Scenario()).run([signal, signal, second]))
        for restricted in (dict(kill=True), dict(short_mode="disabled"), dict(short_exclusions=["INTC"])):
            short = Signal(100, "INTC", "A", -1, "sideways", 20, 12)
            result = Replay(day, dict(CONFIG, **restricted), Scenario()).run([short])
            self.assertFalse(result["orders"])
