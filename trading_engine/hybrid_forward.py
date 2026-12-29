"""Run the 60-day hybrid on forward quotes and the OANDA practice account."""

import argparse
import asyncio
import fcntl
import hashlib
import json
import os
from datetime import UTC, date, datetime, timedelta
from math import floor, isfinite
from pathlib import Path
import sqlite3
import sys
from uuid import uuid4

from .claude_gemini import SHORTS
from .forex_clock import BAR_MS, COMMISSION, utc_ms
from .gemini_ibs import (
    DAY, FINANCING_PER_DAY, LEVERAGE_LIMIT, MARKETS, NY_CANDLES, RISK_FRACTION, load_ny_bars,
    SIZE_LIMIT, session_day, session_open,
)
from .hybrid_forward_feed import Feed, Shadows, SYMBOLS, eligible_rule, utc_start
from .hybrid_practice_broker import Practice, PracticeUnavailable


START_CASH = 3000
MONTHLY = 2000
LENGTH = timedelta(days=14)
OPEN_WINDOW_SECONDS = 120


def now_utc():
    return datetime.now(UTC)


class Ledger:
    def __init__(self, path):
        path.parent.mkdir(parents=True, exist_ok=True)
        self.lock = path.with_suffix(".lock").open("a")
        try:
            fcntl.flock(self.lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            self.lock.close()
            raise ValueError("This paper trial already has a runner") from None
        self.db = sqlite3.connect(path, check_same_thread=False)
        self.db.executescript("""
            PRAGMA journal_mode=WAL;
            CREATE TABLE IF NOT EXISTS snapshot(id INTEGER PRIMARY KEY, state TEXT NOT NULL);
            CREATE TABLE IF NOT EXISTS events(id INTEGER PRIMARY KEY, time TEXT, type TEXT, details TEXT);
        """)
        row = self.db.execute("SELECT state FROM snapshot WHERE id=1").fetchone()
        self.state = json.loads(row[0]) if row else None

    def save(self, kind=None, **details):
        with self.db:
            self.db.execute("INSERT INTO snapshot VALUES(1, ?) ON CONFLICT(id) DO UPDATE SET state=excluded.state",
                            (json.dumps(self.state, allow_nan=False),))
            if kind:
                self.db.execute("INSERT INTO events(time,type,details) VALUES(?,?,?)",
                                (now_utc().isoformat(), kind, json.dumps(details, allow_nan=False)))

    def entry_reserved_at(self, client_id):
        row = self.db.execute(
            "SELECT time, details FROM events WHERE type='claude_entry_reserved' ORDER BY id DESC LIMIT 1"
        ).fetchone()
        if row is not None and json.loads(row[1])["order"]["clientExtensions"]["id"] == client_id:
            return datetime.fromisoformat(row[0])
        return None

    def close(self):
        self.db.close()
        self.lock.close()


def available(view):
    return view["currency"] == "USD" and not view["trades"] and not view["orders"]


def paper_deadline(state):
    # Keep the original end timestamp for the finite trial and its NY shadow.
    if state.get("continuous"):
        return datetime.max.replace(tzinfo=UTC)
    return datetime.fromisoformat(state["end"])


def resume_continuous(ledger, feed, broker, shadow):
    state = ledger.state
    if state.get("continuous"):
        return  # Normal restart. Forward reconciles any pending or open slot.
    if not state.get("complete") or state["slot"] is not None:
        raise ValueError("Continuous mode requires a completed flat trial")
    if tuple(state["feed_identity"]) != feed.identity or feed.offset < state["feed_offset"]:
        raise ValueError("Original quote log missing or truncated")
    check = preflight(broker, feed, shadow)
    state.update(continuous=True, complete=False, feed_offset=feed.offset)
    ledger.save("paper_resumed", cash=state["cash"], trial_end=state["end"], **check)


def deposits_due(state, through):
    start = datetime.fromisoformat(state["start"])
    end = paper_deadline(state)
    first = start.date().replace(day=1)
    while utc_start(first) <= through and utc_start(first) < end:
        if utc_start(first) > start and first.isoformat() not in state["deposits"]:
            yield first.isoformat()
        first = (first.replace(day=28) + timedelta(days=4)).replace(day=1)


def ibs(bar):
    return (bar.close - bar.low) / (bar.high - bar.low)


def gemini_signal(history, day):
    completed = sorted((d, b) for d, b in history.items() if d < day and b.high > b.low)
    if len(completed) < 21 or day - completed[-1][0] > timedelta(days=4):
        return None
    bars = [bar for _, bar in completed[-21:]]
    recent = bars[-1]
    atr = sum(max(bar.high, prior.close) - min(bar.low, prior.close)
              for prior, bar in zip(bars, bars[1:])) / 20
    distance = 2.5 * atr
    return ibs(recent), recent.close, distance


class Forward:
    def __init__(self, ledger, broker, feed, shadow, instruments):
        self.ledger, self.broker, self.feed, self.shadow = ledger, broker, feed, shadow
        self.instruments = instruments
        self.s = ledger.state
        self.end = paper_deadline(self.s)

    def recover_opening(self, slot, account, now):
        """Return a located trade or broker evidence that the entry did not fill."""
        order = self.broker.order("@" + slot["client_id"])
        flat_unchanged = available(account) and float(account["balance"]) == slot["practice_before"]
        if order is not None:
            if (order["instrument"] != slot["market"] or float(order["units"]) != -slot["units"]
                    or order["type"] != "MARKET" or order["timeInForce"] != "FOK"):
                raise ValueError("Practice order does not match the persisted entry")
            if order["state"] == "FILLED" and order.get("tradeOpenedID"):
                return self.broker.trade(order["tradeOpenedID"]), None
            if order["state"] == "CANCELLED" and flat_unchanged:
                return None, "broker_cancelled"
            return None, None

        # A missing lookup is ambiguous while the attempt could still be active.
        # After the intended exit, require an unchanged flat account and agree
        # with the broker's transaction history before releasing the reservation.
        checkpoint = account.get("lastTransactionID")
        if (not flat_unchanged or not checkpoint or slot.get("deadline") is None
                or now.timestamp() * 1000 <= slot["deadline"]):
            return None, None
        before = slot.get("practice_transaction_id")
        if before is None:
            reserved = self.ledger.entry_reserved_at(slot["client_id"])
            if reserved is None:
                return None, None
            history = self.broker.transaction_summary(reserved - timedelta(seconds=1), now)
            if history["lastTransactionID"] == checkpoint and history["count"] == 0 and not history["pages"]:
                return None, "no_broker_transaction"
            return None, None

        history = self.broker.transactions_since(before)
        if history["lastTransactionID"] != checkpoint:
            return None, None
        transactions = history["transactions"]
        if not transactions and before == checkpoint:
            return None, "no_broker_transaction"
        matching = [row for row in transactions if (row.get("clientExtensions") or {}).get("id")
                    == slot["client_id"] or row.get("clientOrderID") == slot["client_id"]]
        if matching and all(row["type"] == "MARKET_ORDER_REJECT"
                            and row.get("rejectReason") not in {None, "CLIENT_ORDER_ID_ALREADY_EXISTS"}
                            for row in matching):
            return None, "broker_rejected"
        return None, None

    def reconcile(self, account, now):
        slot = self.s["slot"]
        if not slot or slot["strategy"] == "gemini":
            if not available(account):
                raise PracticeUnavailable("Unexpected practice order or position blocks entries")
            return
        trade = self.broker.trade(slot.get("trade_id", "@" + slot["client_id"]))
        if trade is None and slot["phase"] == "opening":
            trade, no_fill = self.recover_opening(slot, account, now)
            if no_fill:
                self.s["slot"] = None
                self.ledger.save("claude_entry_reconciled_no_fill", market=slot["market"], reason=no_fill,
                                 transaction_checkpoint=account.get("lastTransactionID"))
                return
        if trade is None:
            raise PracticeUnavailable("Practice entry unresolved; its budget remains reserved")
        if (trade["instrument"] != slot["market"] or
                int(float(trade["initialUnits"])) != -slot["units"]):
            raise ValueError("Practice trade does not match the persisted entry")
        if any(t["id"] != trade["id"] for t in account["trades"]):
            raise PracticeUnavailable("Another practice trade blocks reconciliation")
        if any(order.get("tradeID") != trade["id"] or order["type"] != "STOP_LOSS"
               for order in account["orders"]):
            raise PracticeUnavailable("Unexpected practice order blocks reconciliation")
        if trade["state"] == "CLOSED":
            if account["trades"] or account["orders"]:
                return
            market_pnl = float(trade["realizedPL"]) + float(trade.get("financing", "0"))
            modeled_fee = slot["units"] * COMMISSION
            practice_cash_change = float(account["balance"]) - slot["practice_before"]
            self.s["cash"] += market_pnl - modeled_fee
            self.s["slot"] = None
            self.ledger.save("claude_exit", market=slot["market"], realized_before_model_fee=market_pnl,
                             practice_cash_change=practice_cash_change, modeled_commission=modeled_fee,
                             equity=self.s["cash"])
            return
        if trade["state"] != "OPEN":
            raise PracticeUnavailable("Practice trade status is unresolved")
        if slot["phase"] == "opening":
            slot.update(trade_id=trade["id"], phase="open")
            self.ledger.save("claude_fill", market=slot["market"], units=slot["units"], price=trade["price"])
        stopped = any(order["type"] == "STOP_LOSS" and order.get("tradeID") == trade["id"]
                      for order in account["orders"])
        deadline = datetime.fromtimestamp(slot["deadline"] / 1000, UTC)
        if slot["phase"] == "open" and (now >= min(self.end, deadline) or not stopped):
            slot["phase"] = "closing"
            self.ledger.save("claude_exit_reserved", market=slot["market"], protected=stopped)
            self.broker.close(trade["id"])

    def open_claude(self, tag, now, account):
        rule = SHORTS[tag]
        date_ = now.date()
        when, deadline = (utc_ms(date_, clock, rule.zone) for clock in (rule.start, rule.exit))
        intent_key = f"{date_.isoformat()}:{tag}"
        elapsed = now.timestamp() * 1000 - when
        if (not 0 <= elapsed < 45_000 or intent_key in self.s["decided"] or not self.shadow.enabled(tag)
                or not eligible_rule(tag, date_)):
            return
        self.s["decided"].append(intent_key)
        if not available(account) or self.s["cash"] <= 0:
            self.ledger.save("claude_blocked", rule=tag)
            return
        instrument = SYMBOLS[rule.pair]
        data = self.broker.candles(instrument, datetime.fromtimestamp((when - 13 * BAR_MS) / 1000, UTC),
                                   datetime.fromtimestamp(when / 1000, UTC))
        stamps = data["bid"]["timestamp"]
        prior = [i for i, stamp in enumerate(stamps) if when - 12 * BAR_MS <= stamp < when]
        if [int(stamps[i]) for i in prior] != list(range(when - 12 * BAR_MS, when, BAR_MS)):
            self.ledger.save("claude_blocked_prior_bars", rule=tag)
            return
        index = prior[-1]
        stop = (float(data["bid"]["close"][index]) + float(data["ask"]["close"][index])) / 2 * (1 + rule.stop)
        quote = self.broker.quote(instrument)
        current = now_utc()
        if current >= self.end or not 0 <= current.timestamp() * 1000 - when < 45_000:
            self.ledger.save("claude_open_window_elapsed", rule=tag)
            return
        if (quote.get("tradeable") is not True or not -1 <= current.timestamp() - float(quote["time"]) <= 5
                or not quote["bids"] or not quote["asks"]):
            self.ledger.save("claude_blocked_stale_quote", rule=tag)
            return
        bid, ask = float(quote["bids"][0]["price"]), float(quote["asks"][0]["price"])
        details = self.instruments[instrument]
        precision = int(details["displayPrecision"])
        stop_price = f"{stop:.{precision}f}"
        if not 0 < bid <= ask < float(stop_price):
            self.ledger.save("claude_blocked_invalid_stop", rule=tag)
            return
        rate = float(details["marginRate"])
        conversion = 1.0 if rule.pair == "USDJPY" else ask
        spread_cost = ask - bid if rule.pair == "EURUSD" else (ask - bid) / ask
        used_per_unit = rate * conversion + spread_cost + COMMISSION
        units = min(10_000_000, int(details["maximumOrderUnits"]),
                    floor(self.s["cash"] * rule.multiple / conversion),
                    floor(min(self.s["cash"], float(account["marginAvailable"])) / used_per_unit))
        if units < float(details["minimumTradeSize"]):
            self.ledger.save("claude_blocked_margin", rule=tag)
            return
        client_id = "hyb-" + uuid4().hex
        bound = f"{bid * 0.9999:.{precision}f}"
        params = dict(type="MARKET", instrument=instrument, units=str(-units), timeInForce="FOK",
                      positionFill="OPEN_ONLY", priceBound=bound, stopLossOnFill={"price": stop_price},
                      clientExtensions={"id": client_id}, tradeClientExtensions={"id": client_id})
        self.s["slot"] = dict(strategy="claude", phase="opening", market=instrument, client_id=client_id,
                              units=units, deadline=deadline, practice_before=float(account["balance"]),
                              practice_transaction_id=account["lastTransactionID"])
        self.ledger.save("claude_entry_reserved", order=params)
        result = self.broker.enter(params)
        if "orderRejectTransaction" in result or "orderCancelTransaction" in result:
            self.s["slot"] = None
            self.ledger.save("claude_order_rejected", market=instrument)

    def close_gemini(self, quote, reason):
        slot = self.s["slot"]
        gross = slot["units"] * (quote[2] - slot["entry"]) * self.jpy_rate(slot["market"])
        self.s["cash"] += gross
        self.s["slot"] = None
        self.ledger.save("gemini_exit", market=slot["market"], reason=reason, bid=quote[2],
                         event_ms=quote[0], gross=gross, equity=self.s["cash"])

    def jpy_rate(self, name):
        return self.rate if name == "JP225" else 1.0

    def gemini_entry(self, now, bars, account):
        day = session_day(now)
        opening = session_open(day)
        if day.weekday() >= 5 or day.isoformat() in self.s["gemini_days"]:
            return
        if not 0 <= (now - opening).total_seconds() < OPEN_WINDOW_SECONDS:
            return
        if not self.feed.session or self.feed.session >= int(opening.timestamp() * 1000):
            return
        claude_score, gemini_score = self.shadow.score()
        if claude_score > gemini_score and any(
                eligible_rule(tag, day) and self.shadow.enabled(tag) for tag in SHORTS):
            self.s["gemini_days"].append(day.isoformat())
            self.ledger.save("claude_priority", claude=claude_score, gemini=gemini_score)
            return
        for name, market in MARKETS.items():
            signal = gemini_signal(bars[name], day)
            if signal is None:
                continue
            strength, close, distance = signal
            if not (strength > .8 if name == "XAUUSD" else strength < .2):
                continue
            quote = self.feed.fresh(name, now)
            if quote is None or quote[0] < opening.timestamp() * 1000:
                continue
            if not available(account):
                return
            _, _, bid, ask = quote
            stop = close - distance
            if stop <= 0 or bid <= stop or self.s["cash"] <= 0:
                continue
            rate = self.jpy_rate(name)
            size = SIZE_LIMIT / (ask * rate) if RISK_FRACTION * close / distance > SIZE_LIMIT else (
                RISK_FRACTION / ((ask - stop) * rate))
            cost_per_unit = (ask - bid) * rate + market.commission_per_unit
            cap = LEVERAGE_LIMIT / (bid * rate + LEVERAGE_LIMIT * cost_per_unit)
            units = self.s["cash"] * min(size, cap)
            self.s["cash"] -= units * market.commission_per_unit
            self.s["gemini_days"].append(day.isoformat())
            self.s["slot"] = dict(strategy="gemini", market=name, day=day.isoformat(), entry=ask, stop=stop,
                                  units=units, event_ms=quote[0], session=self.feed.session, financed=[])
            self.s["feed_offset"] = self.feed.offset
            self.ledger.save("gemini_fill", market=name, ask=ask, bid=bid, stop=stop,
                             units=units, event_ms=quote[0], claude=claude_score, gemini=gemini_score)
            return

    def gemini_risk(self, now, bars, events):
        slot = self.s["slot"]
        name = slot["market"]
        for _, session, symbol, quote in events:
            if session == slot["session"] and symbol == name and quote[0] > slot["event_ms"] and quote[2] <= slot["stop"]:
                self.close_gemini(quote, "stop")
                return
        quote = self.feed.fresh(name, now)
        if quote is None:
            return
        if slot["session"] != self.feed.session:
            self.close_gemini(quote, "connection_gap_exit")
            return
        if now >= self.end:
            self.close_gemini(quote, "trial_end")
            return
        entry = date.fromisoformat(slot["day"])
        # Charge each crossed close once, even when no tick arrives during maintenance.
        day = entry
        while day < session_day(now):
            label = day.isoformat()
            if day.weekday() < 5 and label not in slot["financed"]:
                market = MARKETS[name]
                multiplier = 3 if day.weekday() == market.triple_weekday else 1
                cost = slot["units"] * quote[2] * self.jpy_rate(name) * FINANCING_PER_DAY * multiplier
                self.s["cash"] -= cost
                slot["financed"].append(label)
                self.ledger.save("gemini_financing", market=name, amount=cost)
            day += DAY
        held = sorted((day, bar) for day, bar in bars[name].items()
                      if entry <= day < session_day(now)
                      and quote[0] >= session_open(day + DAY).timestamp() * 1000)
        if held and (len(held) >= 2 or (ibs(held[-1][1]) < .5 if name == "XAUUSD" else ibs(held[-1][1]) > .5)):
            self.close_gemini(quote, "daily_exit")
            return

    def step(self):
        if self.s.get("complete"):
            return True
        now = now_utc()
        if now < datetime.fromisoformat(self.s["start"]):
            return
        events = self.feed.read(start_offset=self.s["feed_offset"])
        if tuple(self.s["feed_identity"]) != self.feed.identity:
            raise ValueError("The quote log identity changed; preserve the original trial log")
        for label in deposits_due(self.s, now):
            self.s["cash"] += MONTHLY
            self.s["deposits"].append(label)
            self.ledger.save("virtual_deposit", day=label, amount=MONTHLY)
        bars, jpy = self.shadow.gemini_inputs()
        rates = [(d, rate) for d, rate in jpy.items() if d <= session_day(now)]
        latest, self.rate = max(rates, default=(date.min, 0))
        if self.s["slot"] and self.s["slot"]["strategy"] == "gemini":
            if self.s["slot"]["market"] == "JP225" and (not self.rate or session_day(now) - latest > timedelta(days=4)):
                raise PracticeUnavailable("Current yen conversion unavailable")
            self.gemini_risk(now, bars, events)
        self.s["feed_offset"] = self.feed.offset
        account = self.broker.account_view()
        self.reconcile(account, now)
        if self.s["slot"]:
            self.ledger.save()
            return
        if now >= self.end:
            self.s["complete"] = True
            self.ledger.save("trial_complete", cash=self.s["cash"])
            return True
        if (not any(self.feed.fresh(market, now, seconds=60) for market in MARKETS)
                or not self.rate or session_day(now) - latest > timedelta(days=4)):
            raise PracticeUnavailable("Gemini session or current yen conversion unavailable")
        decision_day = session_day(now)
        self.shadow.advance(decision_day - DAY)
        now = now_utc()
        if now >= self.end or session_day(now) != decision_day:
            return
        bars, jpy = self.shadow.gemini_inputs()
        latest, self.rate = max((d, r) for d, r in jpy.items() if d <= decision_day)
        if self.s.get("score_date") != decision_day.isoformat():
            self.s["score_date"] = decision_day.isoformat()
            claude, gemini = self.shadow.score()
            self.ledger.save("priority_mark", session_date=str(decision_day), cash=self.s["cash"], claude=claude, gemini=gemini)
        self.gemini_entry(now, bars, account)
        if not self.s["slot"]:
            for tag in SHORTS:
                self.open_claude(tag, now, account)
                if self.s["slot"]:
                    break


def preflight(broker, feed, shadow):
    account = broker.account_view()
    if not available(account):
        raise ValueError("The dedicated USD practice account must start flat")
    now = now_utc()
    missing = [market for market in MARKETS if feed.fresh(market, now, seconds=60) is None]
    if missing:
        raise ValueError("Missing fresh Gemini demo quotes for " + ", ".join(missing))
    shadow.advance(session_day(now) - DAY)
    return {"account": "OANDA practice", "gemini_close": "17:00 America/New_York", "gemini_quotes": list(MARKETS),
            "shadow_history_through": shadow.through.isoformat(), "priority_scores": shadow.score()}


def feed_env(path):
    names = {"DUKASCOPY_DEMO_USER", "DUKASCOPY_DEMO_PASSWORD"}
    values = dict(os.environ)
    for line in path.read_text().splitlines():
        key, _, value = line.partition("=")
        if key.strip() in names:
            values[key.strip()] = value.strip().strip("'\"")
    if any(not values.get(name) for name in names):
        raise ValueError("Set the JForex demo login in .env.dukascopy")
    return values


async def loop(forward):
    previous = ""
    while True:
        try:
            if await asyncio.to_thread(forward.step):
                return
            previous = ""
        except PracticeUnavailable as error:
            if str(error) != previous:
                previous = str(error)
                print(previous, file=sys.stderr, flush=True)
        await asyncio.sleep(2)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("action", choices=("feed", "check", "run", "continuous", "status"))
    parser.add_argument("--directory", type=Path, default=Path("runs/hybrid-forward"))
    parser.add_argument("--maven-cache", type=Path, default=Path("runs/hybrid-forward/maven-cache"))
    parser.add_argument("--ny-candles", type=Path, default=NY_CANDLES)
    parser.add_argument("--from-day", type=date.fromisoformat)
    args = parser.parse_args()
    os.umask(0o077)
    quote_path = args.directory / "quotes.csv"
    if args.action == "feed":
        if args.from_day is None:
            seed = load_ny_bars(args.ny_candles)
            args.from_day = min(max(series) for series in seed.values()) + DAY
        env = feed_env(Path(".env.dukascopy"))
        path = quote_path.resolve()
        if " " in str(path):
            raise ValueError("Use a quote directory without spaces")
        cmd = ["mvn", "-B", "-ntp", "-f", "tools/jforex/pom.xml",
               f"-Dmaven.repo.local={args.maven_cache.resolve()}",
               f"-Dexec.args={path} {args.from_day}", "compile", "exec:java"]
        args.directory.mkdir(parents=True, exist_ok=True)
        lock = (args.directory / "quotes.lock").open("a")
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            raise ValueError("The JForex quote bridge is already running") from None
        os.set_inheritable(lock.fileno(), True)
        with (args.directory / "bridge.log").open("a") as output:
            os.dup2(output.fileno(), 1)
            os.dup2(output.fileno(), 2)
            os.execvpe(cmd[0], cmd, env)
    db = args.directory / "trial.sqlite3"
    if args.action == "status":
        if not db.is_file():
            raise ValueError("The trial has not started")
        with sqlite3.connect(f"{db.resolve().as_uri()}?mode=ro", uri=True) as conn:
            row = conn.execute("SELECT state FROM snapshot WHERE id=1").fetchone()
        if not row:
            raise ValueError("The trial has not started")
        state = json.loads(row[0])
        print(json.dumps({k: state.get(k) for k in ("start", "end", "cash", "slot", "deposits", "complete", "continuous")},
                         indent=2))
        return
    broker = Practice(Path(".env.oanda"))
    instruments = broker.instruments()
    if not set(SYMBOLS.values()) <= instruments.keys():
        raise ValueError("Both Claude pairs must be available in OANDA practice")
    feed = Feed(quote_path)
    feed.read()
    shadow = Shadows(feed, broker, ny_candles=args.ny_candles, archive=args.directory / "archive")
    if args.action == "check":
        print(json.dumps(preflight(broker, feed, shadow), indent=2))
        return
    if args.action == "continuous" and not db.is_file():
        raise ValueError("Continuous mode requires the existing paper ledger")
    ledger = Ledger(db)
    try:
        account_key = hashlib.sha256(broker.account.encode()).hexdigest()
        if ledger.state is None:
            if args.action == "continuous":
                raise ValueError("Missing paper snapshot")
            check = preflight(broker, feed, shadow)
            now = now_utc()
            ledger.state = dict(start=now.isoformat(), end=(now + LENGTH).isoformat(), cash=START_CASH,
                                account_key=account_key, slot=None, deposits=[], decided=[],
                                gemini_days=[], feed_offset=feed.offset, feed_identity=list(feed.identity))
            ledger.save("trial_started", **check)
        if ledger.state["account_key"] != account_key:
            raise ValueError("The practice account differs from the saved trial")
        if args.action == "continuous":
            resume_continuous(ledger, feed, broker, shadow)
        # Only a held position needs risk events replayed since the durable cursor.
        live_feed = Feed(quote_path) if ledger.state["slot"] else feed
        shadow.feed = live_feed
        forward = Forward(ledger, broker, live_feed, shadow, instruments)
        asyncio.run(loop(forward))
    finally:
        ledger.close()


if __name__ == "__main__":
    try:
        main()
    except (OSError, ValueError, PracticeUnavailable) as error:
        sys.exit(str(error))
