from datetime import date, datetime, timedelta
from decimal import Decimal as D, ROUND_CEILING
import gzip
from hashlib import sha256
import json
from pathlib import Path
import subprocess
import sys
from tempfile import TemporaryDirectory
import unittest
from dataclasses import replace

from trading_engine.aapl_dip import AAPLDipReplay, aapl_dip_policy
from trading_engine.backtest import SECOND, FeeSchedule, Policy, Quote, Session, replay, timestamp_ns
from trading_engine.rebound import MINUTE
from trading_engine.research import load_manifest, quote_order, session_quotes
from trading_engine.vwap import MinuteBar


DAY = date(2026, 11, 27)
OPEN = timestamp_ns("2026-11-27T14:30:00Z")
CLOSE = timestamp_ns("2026-11-27T18:00:00Z")
SETTLES = date(2026, 11, 30)
SESSION = Session(DAY, OPEN, CLOSE, SETTLES, frozenset({"AAPL"}))
FEES = FeeSchedule(D("0.0000206"), D(0), D("0.000003"))


def quote(second, midpoint):
    when = OPEN + second * SECOND
    mid = D(midpoint)
    return Quote("AAPL", when, when, mid - D("0.01"), mid + D("0.01"), 100, 100)


def setup(minute, *, bounce="353.02"):
    dip = minute * 60
    buy = dip + 60
    return [*[quote(second + 1, "353.30") for second in range(dip - 300, dip, 60)],
            quote(dip, "352.85"), quote(buy, bounce), quote(buy + 1, bounce)]


class AAPLDipTests(unittest.TestCase):
    def run_session(self, tape, *, next_session=False, stop_per_share=None):
        bars = {DAY.isoformat(): {"AAPL": [MinuteBar(OPEN + i * MINUTE, D(353), 100) for i in range(210)]}}
        sessions = [(SESSION, sorted(tape, key=quote_order))]
        if next_session:
            sessions.append((Session(SETTLES, OPEN + 3 * 86_400 * SECOND, CLOSE + 3 * 86_400 * SECOND,
                                     date(2026, 12, 1), SESSION.universe), []))
        return replay(sessions, aapl_dip_policy(Policy(), stop_per_share=stop_per_share), FEES, runner_type=AAPLDipReplay,
                      runner_options={"minute_bars_by_day": bars})

    def test_confirmed_dip_arms_then_places_a_resting_fifty_cent_target(self):
        entry = 31 * 60
        result = self.run_session(setup(30) + [
            quote(entry + 2, "353.57"), quote(entry + 10, "353.65"),
        ])
        checks = result["days"][0]["aapl_dip"]["checks"]
        self.assertEqual([check["entry_status"] for check in checks[:2]], ["dip_armed", "submitted"])
        buy, sell = result["fills"]
        buy_order, target = result["orders"]
        self.assertGreater(buy["quantity"], 8)
        self.assertLessEqual(buy_order["quantity"] * buy_order["limit"], D("2999.99"))
        self.assertEqual(target["limit"], (buy["price"] + D("0.50")).quantize(D("0.01"), rounding=ROUND_CEILING))
        self.assertEqual(target["status"], "filled")
        self.assertEqual(sell["event_ns"], OPEN + (entry + 10) * SECOND)
        self.assertGreaterEqual(sell["price"] - buy["price"], D("0.50"))
        self.assertTrue(result["complete"])

    def test_unconfirmed_dip_places_no_buy(self):
        result = self.run_session(setup(30, bounce="352.99"))
        self.assertEqual(result["days"][0]["aapl_dip"]["checks"][1]["entry_status"], "waiting_for_recovery")
        self.assertFalse(result["orders"])

    def test_later_buy_reuses_sale_proceeds_and_settlement_does_not_duplicate_cash(self):
        tape = setup(30) + [quote(31 * 60 + 2, "353.65")]
        tape += setup(40) + [quote(41 * 60 + 2, "353.65")]
        result = self.run_session(tape, next_session=True)
        first, second = result["days"]
        buys = [fill for fill in result["fills"] if fill["side"] == "buy"]
        self.assertEqual(result["round_trips"], 2)
        self.assertTrue(all(fill["notional"] > D("2995") for fill in buys))
        self.assertEqual(first["settled_cash"], D(0))
        self.assertEqual(first["reusable_cash"], second["settled_cash"])
        self.assertEqual(second["unsettled_sale_proceeds"], D(0))
        self.assertEqual(result["net_pnl"], sum(
            (1 if fill["side"] == "sell" else -1) * fill["notional"] for fill in result["fills"]
        ) - result["fees"])

    def test_stop_replaces_the_resting_target(self):
        result = self.run_session(setup(30) + [quote(31 * 60 + 2, "352.40"), quote(31 * 60 + 3, "352.40")])
        buy, target, stop = result["orders"]
        self.assertEqual(target["status"], "exit_required")
        self.assertEqual(stop["reason"], "stop_loss")
        self.assertEqual(stop["quantity"], buy["quantity"])
        self.assertEqual(result["fills"][-1]["reason"], "stop_loss")
        self.assertTrue(result["complete"])

    def test_forty_cent_stop_triggers_at_the_bid_before_the_percentage_stop(self):
        entry = 31 * 60
        before_stop = quote(entry + 2, "352.68")
        at_stop = quote(entry + 3, "352.67")
        tape = setup(30) + [before_stop, at_stop, quote(entry + 4, "352.67"),
                            quote(entry + 5, "353.65")]
        fixed = self.run_session(tape, stop_per_share=D("0.40"))
        percent = self.run_session(tape)
        self.assertEqual(fixed["orders"][1]["status"], "exit_required")
        self.assertEqual(fixed["orders"][2]["arrival_ns"], at_stop.available_ns + 250_000_000)
        self.assertEqual(fixed["fills"][-1]["reason"], "stop_loss")
        self.assertEqual(percent["fills"][-1]["reason"], "take_profit")

    def test_stop_sells_only_remaining_inventory_after_a_partial_target_fill(self):
        entry = 31 * 60
        thin_bid = replace(quote(entry + 2, "353.65"), bid_size=30)
        result = self.run_session(setup(30) + [
            thin_bid, quote(entry + 3, "352.40"), quote(entry + 4, "352.40"),
        ])
        buy, target, stop = result["fills"]
        self.assertEqual(target["quantity"], 3)
        self.assertEqual(stop["reason"], "stop_loss")
        self.assertEqual(target["quantity"] + stop["quantity"], buy["quantity"])
        self.assertEqual(result["round_trips"], 1)
        self.assertTrue(result["complete"])


class BasketDipTests(unittest.TestCase):
    def test_vwap_filter_selects_only_a_rising_stock_at_the_decision_cutoff(self):
        session = replace(SESSION, universe=frozenset({"AAPL", "AMAT"}))
        tape = setup(30) + [quote(31 * 60 + 2, "353.80"), quote(31 * 60 + 10, "353.80")]
        quotes = sorted([*tape, *[replace(row, symbol="AMAT") for row in tape]], key=quote_order)
        bars = {DAY.isoformat(): {
            # The jump at minute 30 is not usable at the minute 31 check.
            "AAPL": [MinuteBar(OPEN + i * MINUTE, D("353" if i < 30 else "354"), 100) for i in range(210)],
            "AMAT": [MinuteBar(OPEN + i * MINUTE, D("352.90" if i < 15 else "353.10"), 100) for i in range(210)],
        }}
        for rising_vwap, symbol in ((False, "AAPL"), (True, "AMAT")):
            with self.subTest(rising_vwap=rising_vwap):
                result = replay([(session, quotes)], aapl_dip_policy(Policy()), FEES,
                                runner_type=AAPLDipReplay,
                                runner_options=dict(minute_bars_by_day=bars, symbol=None, rising_vwap=rising_vwap))
                self.assertEqual(result["round_trips"], 1)
                self.assertEqual([fill["symbol"] for fill in result["fills"]], [symbol, symbol])
                self.assertEqual(result["fills"][-1]["reason"], "take_profit")
                checks = result["days"][0]["basket_dip"]["checks"]
                recovery = {c["symbol"]: c["entry_status"] for c in checks
                            if c["entry_cutoff_ns"] == OPEN + 31 * MINUTE}
                self.assertEqual(recovery[symbol], "submitted")
                rejected = "AAPL" if rising_vwap else "AMAT"
                self.assertEqual(recovery[rejected], "vwap_not_rising" if rising_vwap else "another_stock_selected")


class AAPLInputTests(unittest.TestCase):
    def test_cli_replays_the_selected_symbol_with_the_baseline_policy(self):
        entry = 31 * 60
        tape = sorted(setup(30) + [
            quote(30 * 60 - 1, "352.85"), quote(entry - 1, "353.02"),
            quote(entry + 2, "353.80"), quote(entry + 10, "353.80"),
        ], key=quote_order)
        with TemporaryDirectory() as folder:
            root = Path(folder)
            sessions, bars = [], {}
            for day in ("2026-11-17", "2026-11-18"):
                opened = datetime.fromisoformat(f"{day}T14:30:00+00:00")
                closed = opened + timedelta(minutes=210)
                snapshot = root / f"{day}-AMAT.jsonl.gz"
                with gzip.open(snapshot, "wt") as file:
                    for row in tape:
                        stamp = opened + timedelta(seconds=(row.event_ns - OPEN) // SECOND)
                        file.write(json.dumps(["AMAT", stamp.isoformat(), str(row.bid), str(row.ask),
                                               row.bid_size, row.ask_size, ["R"]]) + "\n")
                sessions.append(dict(
                    date=day, open=opened.isoformat(), close=closed.isoformat(), settles="2026-11-19",
                    universe=["AAPL", "AMAT"], quote_counts={"AAPL": 1, "AMAT": len(tape)},
                    files=[dict(symbol="AAPL", file="unused.gz", sha256="unused"),
                           dict(symbol="AMAT", file=snapshot.name, sha256=sha256(snapshot.read_bytes()).hexdigest())],
                ))
                bars[day] = {"AAPL": [], "AMAT": [
                    [(opened + timedelta(minutes=i)).isoformat(), "353", 100] for i in range(210)
                ]}
            manifest = root / "manifest.json"
            manifest.write_text(json.dumps(dict(feed="sip", size_unit="shares", sessions=sessions)))
            minute_bars = root / "vwap-minute-bars.json"
            minute_bars.write_text(json.dumps(dict(
                source_manifest_sha256=sha256(manifest.read_bytes()).hexdigest(),
                feed="sip", timeframe="1Min", adjustment="raw", bars=bars,
            )))
            output = root / "report.json"
            result = subprocess.run(
                [sys.executable, "-m", "trading_engine.research", str(manifest),
                 "--strategy", "single-stock-dip", "--dip-symbol", "AMAT", "--vwap-bars", str(minute_bars),
                 "--holdout-start", "2026-11-18", "--replay-workers", "2", "--output", str(output)],
                capture_output=True, text=True,
            )
            self.assertEqual(result.returncode, 0, result.stderr)
            report = json.loads(output.read_text())
        self.assertEqual(report["universe"], ["AMAT"])
        self.assertEqual(report["strategy_rules"]["resting_sell_limit_above_entry_per_share_usd"], "0.50")
        for scenario in report["scenarios"].values():
            self.assertEqual(scenario["policy"]["stop_loss"], "0.0015")
            self.assertEqual(scenario["policy"]["entry_notional"], "3000")
        for window in report["scenarios"]["base"]["windows"].values():
            self.assertEqual(window["round_trips"], 1)
            self.assertEqual([fill["symbol"] for fill in window["fills"]], ["AMAT", "AMAT"])
            self.assertEqual(window["fills"][-1]["reason"], "take_profit")

    def test_sharded_manifest_replays_only_aapl(self):
        with TemporaryDirectory() as folder:
            root = Path(folder)
            dates = ("2026-11-17", "2026-11-18")
            sessions = []
            for day in dates:
                opened, closed = f"{day}T14:30:00Z", f"{day}T21:00:00Z"
                snapshot = root / f"{day}-AAPL.jsonl.gz"
                with gzip.open(snapshot, "wt") as file:
                    file.write(json.dumps(["AAPL", opened, "353", "353.01", 100, 100, ["R"]]) + "\n")
                sessions.append(dict(date=day, open=opened, close=closed, settles="2026-11-19",
                                     universe=["AAPL", "INTC"], files=[
                                         dict(symbol="AAPL", file=snapshot.name,
                                              sha256=sha256(snapshot.read_bytes()).hexdigest()),
                                         dict(symbol="INTC", file="unused.gz", sha256="unused"),
                                         dict(symbol="QQQ", file="unused-qqq.gz", sha256="unused"),
                                     ]))
            path = root / "manifest.json"
            path.write_text(json.dumps(dict(feed="sip", size_unit="shares", sessions=sessions)))
            _, windows = load_manifest(path, date(2026, 11, 18), only_symbol="AAPL")
            session, files = windows["holdout"][0]
            self.assertEqual(session.universe, SESSION.universe)
            self.assertEqual([row.symbol for row in session_quotes(session, files, 50, None)], ["AAPL"])
