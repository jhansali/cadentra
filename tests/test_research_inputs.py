from contextlib import nullcontext
from datetime import date, datetime
from decimal import Decimal as D
import gzip
from http.client import IncompleteRead
import json
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch

from trading_engine.alpaca_history import AlpacaHistory, PAPER, download_parallel, download_symbol
from trading_engine.backtest import Session, timestamp_ns
from trading_engine.research import CompletedMove, completed_moves, fit_entry_forecasts, load_quotes, session_quotes


class ResearchInputTests(unittest.TestCase):
    def setUp(self):
        self.directory = TemporaryDirectory()
        self.addCleanup(self.directory.cleanup)
        self.root = Path(self.directory.name)
        self.session = Session(date(2026, 11, 30), timestamp_ns("2026-11-30T14:30:00Z"),
                               timestamp_ns("2026-11-30T21:00:00Z"), date(2026, 12, 1),
                               frozenset({"AMD", "INTC"}))

    def write_snapshot(self, name, rows):
        path = self.root / f"{name}.jsonl.gz"
        with gzip.open(path, "wt", encoding="utf-8") as file:
            for row in rows:
                file.write(json.dumps(row) + "\n")
        return path

    @staticmethod
    def row(symbol, time, price="50.00"):
        return [symbol, f"2026-11-30T{time}Z", price, "50.01", 100, 100, ["R"]]

    def test_sharded_stream_matches_legacy_order_and_stable_ties(self):
        amd = [self.row("AMD", "14:30:00.000000123"), self.row("AMD", "14:30:00.000000123", "49.99")]
        intc = [self.row("INTC", "14:30:00.000000122"), self.row("INTC", "14:30:00.000000123")]
        qqq = [self.row("QQQ", "14:30:01"), self.row("QQQ", "20:59:59")]
        streams = {symbol: self.write_snapshot(symbol, rows)
                   for symbol, rows in (("INTC", intc), ("QQQ", qqq), ("AMD", amd))}
        legacy = self.write_snapshot("combined", amd + intc + qqq)
        for lag in (50, 100):
            self.assertEqual(list(session_quotes(self.session, streams, lag, 30)), load_quotes(legacy, lag))

    def test_coverage_guard_rejects_benchmark_tail_after_modeled_close(self):
        benchmark = self.write_snapshot("QQQ", [self.row("QQQ", "14:30:01"), self.row("QQQ", "20:59:59.990")])
        with self.assertRaisesRegex(ValueError, "lacks valid benchmark quotes"):
            session_quotes(self.session, {"QQQ": benchmark}, 100, 30)

    def test_sharded_iterator_rejects_descending_source_time(self):
        amd = self.write_snapshot("AMD", [self.row("AMD", "14:31:01"), self.row("AMD", "14:31:00")])
        benchmark = self.write_snapshot("QQQ", [self.row("QQQ", "14:30:01"), self.row("QQQ", "20:59:59")])
        with self.assertRaisesRegex(ValueError, "out-of-order quotes"):
            list(session_quotes(self.session, {"AMD": amd, "QQQ": benchmark}, 50, 30))


class CostGateCalibrationTests(unittest.TestCase):
    def test_outcome_uses_fill_midpoints_and_separate_execution_cost(self):
        fills = [
            dict(order_id=1, symbol="TEST", side="buy", quantity=1, price=D("100.05"),
                 spread_cost=D("0.03"), slippage_cost=D("0.02"), event_ns=100),
            dict(order_id=2, symbol="TEST", side="sell", quantity=1, price=D("100.12"),
                 spread_cost=D("0.06"), slippage_cost=D("0.02"), event_ns=200),
        ]
        self.assertEqual(completed_moves(fills, {1: D(17)}), [CompletedMove(200, D(17), D(20), D(13))])

    def test_calibration_weights_fractional_partial_fills_by_quantity(self):
        buy = dict(order_id=1, symbol="TEST", side="buy", quantity=D("0.25"), price=D("100.05"),
                   spread_cost=D("0.0075"), slippage_cost=D("0.005"), event_ns=100)
        sells = [
            dict(order_id=2, symbol="TEST", side="sell", quantity=D("0.5"), price=D("100.12"),
                 spread_cost=D("0.03"), slippage_cost=D("0.01"), event_ns=200),
        ]
        fills = [buy, dict(buy, event_ns=101), *sells]
        self.assertEqual(completed_moves(fills, {1: D(17)}), [CompletedMove(200, D(17), D(20), D(13))])

    def test_estimate_uses_only_prior_completed_outcomes_and_requires_five_per_band(self):
        session = Session(date(2026, 11, 30), 100, 200, date(2026, 12, 1), frozenset({"TEST"}))
        low_band = [CompletedMove(99, D(8), D(move), D(7)) for move in [1, 2, 3, 4, 5]]
        sparse_band = [CompletedMove(98, D(15), D(20), D(8)) for _ in range(4)]
        future = [CompletedMove(100, D(8), D(1000), D(999)),
                  CompletedMove(101, D(15), D(1000), D(999))]
        forecasts, diagnostics = fit_entry_forecasts(low_band + sparse_band + future, [session])
        self.assertEqual(set(forecasts[session.day]), {"below_10"})
        self.assertEqual(forecasts[session.day]["below_10"].gross_move_bps, D(3))
        self.assertEqual(forecasts[session.day]["below_10"].execution_cost_bps, D(7))
        self.assertEqual(diagnostics[session.day.isoformat()]["10_to_below_20"], dict(trades=4, forecast=None))


class HistoricalDownloadTests(unittest.TestCase):
    class Provider:
        def __init__(self):
            self.requests = []

        def get(self, endpoint, path, **params):
            return [{"date": "2026-11-27", "open": "09:30", "close": "13:00",
                     "settlement_date": "2026-11-30"}]

        def quote_pages(self, symbols, start, end, feed):
            symbol, = symbols
            self.requests.append((symbol, start, end, feed))
            yield {symbol: [{"t": start, "bp": "50.00", "ap": "50.01", "bs": 100, "as": 100, "c": ["R"]}]}

    def test_full_session_download_includes_early_close_and_benchmark_edges(self):
        class FixedDateTime(datetime):
            @classmethod
            def now(cls, tz=None):
                return cls.fromisoformat("2026-12-01T12:00:00+00:00").astimezone(tz)

        client = self.Provider()
        day = date(2026, 11, 27)
        with TemporaryDirectory() as folder:
            output = Path(folder)
            with patch("trading_engine.alpaca_history.datetime", FixedDateTime):
                download_parallel(client, output, day, day, ["INTC"], "iex", workers=2)
            manifest = json.loads((output / "manifest.json").read_text())
        session, = manifest["sessions"]
        self.assertIsNone(manifest["opening_minutes"])
        self.assertEqual(session["settles"], "2026-11-30")
        self.assertCountEqual(client.requests, [
            ("INTC", "2026-11-27T14:30:00+00:00", "2026-11-27T18:00:00+00:00", "iex"),
            ("QQQ", "2026-11-27T14:30:00+00:00", "2026-11-27T14:30:30+00:00", "iex"),
            ("QQQ", "2026-11-27T17:59:30+00:00", "2026-11-27T18:00:00+00:00", "iex"),
        ])

    def test_full_qqq_download_covers_both_etfs_for_the_entire_session(self):
        client = self.Provider()
        day = date(2026, 11, 27)
        with TemporaryDirectory() as folder, patch("trading_engine.alpaca_history.datetime", wraps=datetime) as clock:
            clock.now.return_value = datetime.fromisoformat("2026-12-01T12:00:00+00:00")
            output = Path(folder)
            download_parallel(client, output, day, day, ["QQQM"], "sip", workers=2, full_qqq=True)
            manifest = json.loads((output / "manifest.json").read_text())
        self.assertIsNone(manifest["benchmark_edge_seconds"])
        self.assertEqual(manifest["sessions"][0]["quote_counts"], {"QQQ": 1, "QQQM": 1})
        self.assertCountEqual(client.requests, [
            (symbol, "2026-11-27T14:30:00+00:00", "2026-11-27T18:00:00+00:00", "sip")
            for symbol in ("QQQ", "QQQM")
        ])

    def test_resume_checks_snapshot_identity_and_integrity(self):
        client = self.Provider()
        with TemporaryDirectory() as folder:
            output = Path(folder)
            args = (client, output, "2026-11-27", "INTC", "2026-11-27T14:30:00+00:00",
                    "2026-11-27T18:00:00+00:00", "iex", None)
            checkpoint = download_symbol(*args)
            self.assertEqual(download_symbol(*args), checkpoint)
            self.assertEqual(len(client.requests), 1)
            (output / checkpoint["file"]).write_bytes(b"corrupted")
            with self.assertRaisesRegex(ValueError, "Cached snapshot does not match"):
                download_symbol(*args)

    def test_extension_fetches_only_new_stocks_and_preserves_existing_manifest(self):
        client = self.Provider()
        day = date(2026, 11, 27)
        with TemporaryDirectory() as folder:
            original = Path(folder) / "original"
            expanded = Path(folder) / "expanded"
            with patch("trading_engine.alpaca_history.datetime", wraps=datetime) as clock:
                clock.now.return_value = datetime.fromisoformat("2026-12-01T12:00:00+00:00")
                download_parallel(client, original, day, day, ["INTC"], "sip", workers=1)
            original_path = original / "manifest.json"
            original_bytes = original_path.read_bytes()
            client.requests.clear()
            download_parallel(client, expanded, None, None, ["AAPL"], "sip", workers=1, extend_manifest=original_path)
            manifest = json.loads((expanded / "manifest.json").read_text())
            session, = manifest["sessions"]
            self.assertEqual(session["universe"], ["AAPL", "INTC"])
            self.assertEqual(session["quote_counts"], {"AAPL": 1, "INTC": 1, "QQQ": 2})
            self.assertEqual({item["symbol"]: item["file"] for item in session["files"]},
                             {"AAPL": "2026-11-27-AAPL.jsonl.gz", "INTC": "../original/2026-11-27-INTC.jsonl.gz",
                              "QQQ": "../original/2026-11-27-QQQ.jsonl.gz"})
            self.assertEqual(original_path.read_bytes(), original_bytes)
            self.assertEqual(client.requests, [("AAPL", "2026-11-27T14:30:00+00:00", "2026-11-27T18:00:00+00:00", "sip")])
            (original / "2026-11-27-INTC.jsonl.gz").write_bytes(b"corrupted")
            with self.assertRaisesRegex(ValueError, "Source quote checksum mismatch"):
                download_parallel(client, Path(folder) / "broken", None, None, ["AAPL"], "sip", workers=1,
                                  extend_manifest=original_path)

    def test_incomplete_http_body_retries_the_same_read(self):
        with TemporaryDirectory() as folder:
            env = Path(folder) / ".env"
            env.write_text("APCA_API_KEY_ID=testkey\nAPCA_API_SECRET_KEY=testsecret\n")
            client = AlpacaHistory(env)
        interrupted = SimpleNamespace(read=Mock(side_effect=IncompleteRead(b'{"example":')))
        complete = SimpleNamespace(read=Mock(return_value=b'{"example": true}'), headers={})
        opener = Mock()
        opener.open.side_effect = [nullcontext(interrupted), nullcontext(complete)]
        client.openers.opener = opener

        with patch("trading_engine.alpaca_history.time.sleep"):
            result = client.get(PAPER, "calendar")

        self.assertEqual(result, {"example": True})
        self.assertEqual(opener.open.call_count, 2)
        self.assertEqual(opener.open.call_args_list[0], opener.open.call_args_list[1])
