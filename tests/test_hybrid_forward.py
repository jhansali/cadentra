from datetime import UTC, datetime, timedelta
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import TestCase
from unittest.mock import Mock, patch

from trading_engine.hybrid_forward import Forward, Ledger, deposits_due, resume_continuous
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
                broker.order.return_value = None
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

    def opening_fixture(self, *, checkpoint="42"):
        now = datetime(2026, 12, 21, 17, tzinfo=UTC)
        slot = {"strategy": "claude", "phase": "opening", "market": "EUR_USD", "client_id": "hyb-a1",
                "units": 1000, "practice_before": 100_000.0,
                "deadline": int((now - timedelta(hours=1)).timestamp() * 1000)}
        if checkpoint is not None:
            slot["practice_transaction_id"] = checkpoint
        account = {"currency": "USD", "balance": "100000.0", "trades": [], "orders": [],
                   "lastTransactionID": "42"}
        broker = Mock()
        broker.trade.return_value = None
        broker.order.return_value = None
        forward = Forward.__new__(Forward)
        forward.s = {"cash": 3000.0, "slot": slot}
        forward.ledger = Mock()
        forward.broker = broker
        return forward, account, now

    def test_expired_entry_without_broker_transactions_releases_slot(self):
        forward, account, now = self.opening_fixture()
        forward.broker.transactions_since.return_value = {"lastTransactionID": "42", "transactions": []}
        forward.reconcile(account, now)
        self.assertIsNone(forward.s["slot"])
        self.assertEqual(forward.s["cash"], 3000)
        forward.broker.order.assert_called_once_with("@hyb-a1")
        forward.broker.transactions_since.assert_called_once_with("42")
        forward.ledger.save.assert_called_once_with("claude_entry_reconciled_no_fill", market="EUR_USD",
                                                    reason="no_broker_transaction", transaction_checkpoint="42")
        forward.broker.enter.assert_not_called()
        forward.broker.close.assert_not_called()

    def test_legacy_entry_uses_its_audit_timestamp_after_restart(self):
        forward, account, now = self.opening_fixture(checkpoint=None)
        reserved = now - timedelta(hours=5)
        with TemporaryDirectory() as temp:
            path = Path(temp) / "trial.sqlite3"
            ledger = Ledger(path)
            ledger.state = forward.s
            with patch("trading_engine.hybrid_forward.now_utc", return_value=reserved):
                ledger.save("claude_entry_reserved", order={"clientExtensions": {"id": "hyb-a1"}})
            ledger.close()
            ledger = Ledger(path)
            try:
                forward.ledger, forward.s = ledger, ledger.state
                forward.broker.transaction_summary.return_value = {"lastTransactionID": "42", "count": 0,
                                                                    "pages": []}
                forward.reconcile(account, now)
                forward.broker.transaction_summary.assert_called_once_with(reserved - timedelta(seconds=1), now)
                self.assertIsNone(ledger.state["slot"])
                self.assertEqual(ledger.state["cash"], 3000)
            finally:
                ledger.close()

    def test_unexpired_entry_does_not_release_on_missing_records(self):
        forward, account, now = self.opening_fixture()
        forward.s["slot"]["deadline"] = int((now + timedelta(minutes=1)).timestamp() * 1000)
        with self.assertRaises(PracticeUnavailable):
            forward.reconcile(account, now)
        self.assertIsNotNone(forward.s["slot"])
        forward.broker.transactions_since.assert_not_called()

    def test_disagreeing_account_and_transaction_views_keep_the_reservation(self):
        forward, account, now = self.opening_fixture()
        forward.broker.transactions_since.return_value = {"lastTransactionID": "43", "transactions": []}
        with self.assertRaises(PracticeUnavailable):
            forward.reconcile(account, now)
        self.assertIsNotNone(forward.s["slot"])
        forward.ledger.save.assert_not_called()

    def test_matching_reject_releases_but_other_activity_keeps_the_reservation(self):
        forward, account, now = self.opening_fixture()
        account["lastTransactionID"] = "43"
        reject = {"type": "MARKET_ORDER_REJECT", "clientExtensions": {"id": "hyb-other"},
                  "rejectReason": "MARKET_HALTED"}
        forward.broker.transactions_since.return_value = {"lastTransactionID": "43", "transactions": [reject]}
        with self.assertRaises(PracticeUnavailable):
            forward.reconcile(account, now)
        reject["clientExtensions"]["id"] = "hyb-a1"
        forward.reconcile(account, now)
        self.assertIsNone(forward.s["slot"])
        forward.ledger.save.assert_called_once_with("claude_entry_reconciled_no_fill", market="EUR_USD",
                                                    reason="broker_rejected", transaction_checkpoint="43")

    def test_filled_order_recovers_trade_by_numeric_id(self):
        forward, account, now = self.opening_fixture()
        forward.broker.order.return_value = {"instrument": "EUR_USD", "units": "-1000", "type": "MARKET",
                                             "timeInForce": "FOK", "state": "FILLED", "tradeOpenedID": "50"}
        forward.broker.trade.side_effect = [None, {"id": "50", "instrument": "EUR_USD", "initialUnits": "-1000",
                                                  "state": "CLOSED", "realizedPL": "1.00"}]
        account["balance"] = "100001"
        forward.reconcile(account, now)
        self.assertIsNone(forward.s["slot"])
        self.assertAlmostEqual(forward.s["cash"], 3000.965)
        self.assertEqual([call.args[0] for call in forward.broker.trade.call_args_list], ["@hyb-a1", "50"])
        forward.broker.transactions_since.assert_not_called()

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


class ContinuousTest(TestCase):
    def setUp(self):
        temp = TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.path = Path(temp.name) / "trial.sqlite3"
        self.ledger = Ledger(self.path)
        self.addCleanup(lambda: self.ledger.close())
        self.ledger.state = dict(start="2026-12-10T00:00:00+00:00", end="2026-12-24T00:00:00+00:00",
                                 complete=True, slot=None, cash=3056.585525, deposits=[],
                                 feed_identity=[1, 2], feed_offset=25, decided=["prior"])
        self.ledger.save("trial_complete")
        self.feed = Mock(identity=(1, 2), offset=50)

    @patch("trading_engine.hybrid_forward.preflight", return_value={})
    def test_resume_preserves_cash_and_restart_preserves_reservation(self, check):
        jan = datetime(2027, 1, 1, tzinfo=UTC)
        self.assertEqual(list(deposits_due(self.ledger.state, jan)), [])
        resume_continuous(self.ledger, self.feed, None, None)
        self.ledger.close()
        self.ledger = Ledger(self.path)
        state = self.ledger.state
        self.assertFalse(state["complete"])
        self.assertEqual(state["cash"], 3056.585525)
        self.assertEqual(state["decided"], ["prior"])
        self.assertGreater(Forward(self.ledger, None, self.feed, None, {}).end, jan)
        self.assertEqual(list(deposits_due(state, jan)), ["2027-01-01"])
        state["deposits"].append("2027-01-01")
        state["slot"] = {"phase": "opening"}
        self.feed.offset = 100
        resume_continuous(self.ledger, self.feed, None, None)
        self.assertEqual(state["slot"]["phase"], "opening")
        self.assertEqual(state["feed_offset"], 50)
        self.assertEqual(list(deposits_due(state, jan)), [])
        check.assert_called_once()
        self.assertEqual(self.ledger.db.execute("SELECT type FROM events ORDER BY id").fetchall(),
                         [("trial_complete",), ("paper_resumed",)])

    def test_refuse_unsafe_transition(self):
        for change in ({"complete": False}, {"slot": {"phase": "open"}},
                       {"feed_offset": 60}, {"feed_identity": [1, 3]}):
            with self.subTest(change=change):
                self.ledger.state = self.ledger.state | change
                with self.assertRaises(ValueError):
                    resume_continuous(self.ledger, self.feed, None, None)
                self.ledger.state.update(complete=True, slot=None, feed_offset=25, feed_identity=[1, 2])
        with patch("trading_engine.hybrid_forward.preflight", side_effect=PracticeUnavailable("offline")):
            with self.assertRaises(PracticeUnavailable):
                resume_continuous(self.ledger, self.feed, None, None)
        self.assertTrue(self.ledger.state["complete"])
        self.assertNotIn("continuous", self.ledger.state)
