from datetime import UTC, datetime
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import TestCase
from unittest.mock import Mock

from trading_engine.hybrid_forward import Forward, Ledger, deposits_due
from trading_engine.hybrid_forward_feed import Feed
from trading_engine.hybrid_practice_broker import PracticeUnavailable


class ForwardTest(TestCase):
    def test_unknown_write_survives_restart_until_broker_confirms_trade_closed(self):
        with TemporaryDirectory() as temp:
            path = Path(temp) / "trial.sqlite3"
            ledger = Ledger(path)
            ledger.state = {
                "slot": {"strategy": "claude", "phase": "opening", "market": "EUR_USD",
                         "client_id": "hyb-a1", "units": 1000, "practice_before": 100_000.0},
                "cash": 3000,
            }
            ledger.save("entry_reserved")
            ledger.close()

            ledger = Ledger(path)
            try:
                broker = Mock()
                forward = Forward.__new__(Forward)
                forward.s, forward.ledger, forward.broker = ledger.state, ledger, broker
                account = {"currency": "USD", "balance": "100001", "trades": [], "orders": []}
                now = datetime(2026, 12, 10, tzinfo=UTC)
                broker.trade.return_value = None
                with self.assertRaisesRegex(PracticeUnavailable, "remains reserved"):
                    forward.reconcile(account, now)
                self.assertEqual(ledger.state["slot"]["phase"], "opening")
                broker.enter.assert_not_called()
                broker.close.assert_not_called()

                broker.trade.return_value = {
                    "id": "1", "instrument": "EUR_USD", "initialUnits": "-1000", "state": "CLOSED",
                    "realizedPL": "1.00", "financing": "0",
                }
                forward.reconcile(account, now)
                self.assertIsNone(ledger.state["slot"])
                self.assertAlmostEqual(ledger.state["cash"], 3000.965)
                forward.reconcile(account, now)
                self.assertAlmostEqual(ledger.state["cash"], 3000.965)
            finally:
                ledger.close()

    def test_monthly_credit_is_due_once_within_the_trial(self):
        state = {"start": "2026-12-25T02:00:00+00:00", "end": "2027-01-08T02:00:00+00:00",
                 "deposits": []}
        through = datetime(2027, 1, 2, tzinfo=UTC)
        self.assertEqual(list(deposits_due(state, through)), ["2027-01-01"])
        state["deposits"].append("2027-01-01")
        self.assertFalse(list(deposits_due(state, through)))

    def test_quote_cursor_replays_only_unprocessed_ticks_and_recognizes_gap(self):
        with TemporaryDirectory() as temp:
            path = Path(temp) / "quotes.csv"
            first = b"session,1000\ntick,US500,1001,1001,98,99\n"
            path.write_bytes(first + b"tick,US500,1002,1002,97,98\ngap,1003\n")
            feed = Feed(path)
            events = feed.read(start_offset=len(first))
            self.assertEqual([event[3][2] for event in events], [97])
            self.assertIsNone(feed.session)
            self.assertIsNone(feed.fresh("US500", datetime.fromtimestamp(1.003, UTC)))
