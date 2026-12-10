"""Scheduled forex shorts and historical bid/ask inputs for Cadentra."""

from collections import Counter
from dataclasses import dataclass
from datetime import date, datetime, time, timedelta, timezone
from hashlib import file_digest
from math import log
from pathlib import Path
from zoneinfo import ZoneInfo

import numpy as np

MINUTE_MS = 60_000
BAR_MS = 5 * MINUTE_MS
SETTLEMENT_DAYS = (5, 10, 15, 20, 25, 30)
START_CAPITAL = 3000.0
COMMISSION = 3.5 / 100_000
DATA_ROOT = Path("forex_data/download")
TRAIN_END = date(2020, 12, 31)


@dataclass(frozen=True)
class Rule:
    tag: str
    pair: str
    zone: str
    start: time
    exit: time
    weight: float
    training_vol: float
    window: int
    stop: float

    @property
    def multiple(self):
        return self.weight * 629 * 2.26 * .1 / self.training_vol


RULES = (
    Rule("yen_short", "USDJPY", "Asia/Tokyo", time(9, 55), time(10, 30), .5, 9.89, 140, .005),
    Rule("euro_short", "EURUSD", "Europe/London", time(9), time(13), 1, 21.98, 500, .01),
)


def utc_ms(day, clock, zone):
    return int(datetime.combine(day, clock, ZoneInfo(zone)).timestamp()) * 1000


def settlement_day(day):
    return day.weekday() < 5 and (
        day.day in SETTLEMENT_DAYS or
        (day.weekday() == 4 and any((day + timedelta(days=n)).day in SETTLEMENT_DAYS for n in (1, 2)))
    )


def load(con, root, pair):
    paths = {}
    sides = {}
    for side in ("bid", "ask"):
        files = sorted(root.glob(f"{pair.lower()}-m5-{side}-*.csv"))
        if len(files) != 1:
            raise ValueError(f"Expected exactly one {pair} {side} CSV")
        path = files[0]
        with path.open("rb") as stream:
            paths[side] = dict(file=path.name, sha256=file_digest(stream, "sha256").hexdigest())
        rows = con.execute(
            """SELECT timestamp, open, high, low, close FROM read_csv(?,
            columns={'timestamp':'BIGINT','open':'DOUBLE','high':'DOUBLE','low':'DOUBLE','close':'DOUBLE'},
            header=true)""", [str(path)],
        ).fetchnumpy()
        index = rows["timestamp"]
        if (not len(index) or np.ma.is_masked(index) or np.any(np.diff(index) <= 0)
                or np.any(index % BAR_MS)):
            raise ValueError(f"Invalid or unordered timestamp in {path.name}")
        o, h, low, c = (rows[k] for k in ("open", "high", "low", "close"))
        if (any(np.ma.is_masked(a) for a in (o, h, low, c))
                or np.any(~np.isfinite(o+h+low+c)) or np.any(low <= 0)
                or np.any(h < np.maximum(o,c)) or np.any(low > np.minimum(o,c))):
            raise ValueError(f"Invalid OHLC in {path.name}")
        sides[side] = rows
    bid, ask = sides["bid"], sides["ask"]
    t = bid["timestamp"]
    if not np.array_equal(t, ask["timestamp"]) or any(np.any(bid[k] > ask[k]) for k in ("open", "close")):
        raise ValueError(f"Unmatched or crossed {pair} quotes")
    def stamp(i):
        return datetime.fromtimestamp(int(t[i]) / 1000, timezone.utc).isoformat()

    audit = dict(files=paths, bars=len(t), first_utc=stamp(0), last_utc=stamp(-1),
                 missing_intervals=int(np.sum(np.diff(t) > BAR_MS)))
    return sides, audit


def order_prices(bars, rule, first, last):
    """Trade at executable opens and stop on the closing side's OHLC."""
    bid, ask = bars["bid"], bars["ask"]
    entry = float(bid["open"][first])
    previous = float((ask["close"][first-1] + bid["close"][first-1]) / 2)
    stop = previous * (1 + rule.stop)
    price = float(ask["open"][last])
    hits = np.flatnonzero(ask["high"][first:last] >= stop)
    position = last
    reason = "clock"
    if len(hits):
        position = first + int(hits[0])
        price = max(float(ask["open"][position]), stop)
        reason = "stop_gap" if price != stop else "stop"
    return entry, price, stop, reason, int(ask["timestamp"][position])


def opportunities(sides):
    counters = {rule.tag: Counter() for rule in RULES}
    signals = []
    for rule in RULES:
        bars = sides[rule.pair]
        t = bars["bid"]["timestamp"]
        zone = ZoneInfo(rule.zone)
        first_date, last_date = (datetime.fromtimestamp(int(t[i]) / 1000, zone).date() for i in (0, -1))
        for j in range((last_date - first_date).days + 1):
            day = first_date + timedelta(days=j)
            if day.weekday() >= 5 or (rule.window == 140 and not settlement_day(day)):
                continue
            counts = counters[rule.tag]
            counts["scheduled"] += 1
            opened, closed = (utc_ms(day, tm, rule.zone) for tm in (rule.start, rule.exit))
            i, k = (int(t.searchsorted(stamp)) for stamp in (opened, closed))
            if i < 600 or i >= len(t) or t[i] != opened:
                counts["missing_entry_or_warmup"] += 1
                continue
            if not np.array_equal(t[i-12:i], opened - BAR_MS * np.arange(12, 0, -1)):
                counts["prior_hour_gap"] += 1
                continue
            if (k >= len(t) or t[k] != closed or k-i != (closed-opened)//BAR_MS
                    or np.any(np.diff(t[i:k+1]) != BAR_MS)):
                counts["incomplete_trade_window"] += 1
                continue
            entry, exit_, stop, reason, exit_time = order_prices(bars, rule, i, k)
            actual_spread = float((bars["ask"]["open"][i] - bars["bid"]["open"][i] +
                                  bars["ask"]["open"][k] - bars["bid"]["open"][k]) / 2)
            paper = -log(float(bars["ask"]["open"][k] / bars["bid"]["open"][i])) * 1e4
            signals.append(dict(day=day.isoformat(), tag=rule.tag, pair=rule.pair, direction=-1,
                                entry_ms=opened, exit_bar_ms=exit_time, exit=exit_, entry=entry, stop=stop,
                                reason=reason, paper_move_bps=paper, spread_price=actual_spread))
    return sorted(signals, key=lambda s: (s["entry_ms"], s["tag"])), counters


def paper_return_bps(signal, pair, commission=COMMISSION):
    dollars_per_unit = 1 if pair == "USDJPY" else signal["entry"]
    return signal["paper_move_bps"] - commission / dollars_per_unit * 1e4
