"""Point-in-time input and standalone performance histories for the practice hybrid."""

from collections import deque
from datetime import UTC, date, datetime, time, timedelta
from math import isfinite, log, prod
from pathlib import Path
import json
import subprocess
import time as clock

import numpy as np

from .claude_gemini import ClaudeReplay, SHORTS, daily_return_factors
from .forex_clock import BAR_MS, order_prices, paper_return_bps, settlement_day, utc_ms
from .gemini_ibs import Bar, DAY, MARKETS, jpy_closes, load_bars, read_rows, replay
from .hybrid_practice_broker import PracticeUnavailable


ROOT = Path("forex_data/download")
BASELINE = Path("runs/claude-gemini-recent-priority/evaluation/daily.csv")
FX_SEED = Path("runs/forex-practice/safety-switch-seed.json")
SYMBOLS = {"USDJPY": "USD_JPY", "EURUSD": "EUR_USD"}


def utc_start(day):
    return datetime.combine(day, time(), UTC)


class Feed:
    def __init__(self, path):
        self.path = path
        self.offset = 0
        self.session = None
        self.quotes = {}
        self.bars = {symbol: {} for symbol in MARKETS}
        self.jpy = {}
        self.completed = set()
        self.identity = None

    def read(self, start_offset=None):
        """Read complete append-only records, returning risk events after the saved cursor."""
        events = []
        with self.path.open("rb") as stream:
            stat = self.path.stat()
            identity = (stat.st_dev, stat.st_ino)
            if self.identity not in {None, identity} or stat.st_size < max(self.offset, start_offset or 0):
                raise ValueError("Quote log was replaced or truncated")
            self.identity = identity
            stream.seek(self.offset)
            while line := stream.readline():
                if not line.endswith(b"\n"):
                    break
                kind, *fields = line.decode("ascii").strip().split(",")
                self.offset = stream.tell()
                if kind in {"session", "gap"}:
                    self.session = int(fields[0]) if kind == "session" else None
                    self.quotes.clear()
                elif kind == "bar":
                    name, label, *prices = fields
                    day = date.fromisoformat(label)
                    bar = Bar(*map(float, prices))
                    if not (0 < bar.low <= min(bar.open, bar.close) <= max(bar.open, bar.close)
                            <= bar.high < float("inf")):
                        raise ValueError("Invalid Gemini bid candle")
                    self.bars[name][day] = bar
                elif kind == "jpy":
                    rate = float(fields[1])
                    if not 0 < rate < 1:
                        raise ValueError("Invalid JPY conversion")
                    self.jpy[date.fromisoformat(fields[0])] = rate
                elif kind == "complete":
                    self.completed.add(date.fromisoformat(fields[0]))
                elif kind == "tick":
                    name, event, received, bid, ask = fields
                    bid, ask = float(bid), float(ask)
                    if name not in {*MARKETS, "USDJPY"} or not 0 < bid <= ask < float("inf"):
                        raise ValueError("Invalid demo bid/ask")
                    quote = (int(event), int(received), bid, ask)
                    prior = self.quotes.get(name)
                    if self.session is None or (prior and quote[0] < prior[0]):
                        continue
                    self.quotes[name] = quote
                    if start_offset is not None and self.offset > start_offset and name in MARKETS:
                        events.append((self.offset, self.session, name, quote))
                else:
                    raise ValueError("Unknown quote bridge record")
        return events

    def fresh(self, name, now, seconds=15):
        quote = self.quotes.get(name)
        if quote and self.session is not None:
            stamp = now.timestamp() * 1000
            if all(-1000 <= stamp - t <= seconds * 1000 for t in quote[:2]):
                return quote
        return None


def eligible_rule(tag, day):
    return day.weekday() < 5 and (tag != "yen_short" or settlement_day(day))


def fx_shadow_signal(rule, day, candles):
    start, end = (utc_ms(day, clock, rule.zone) for clock in (rule.start, rule.exit))
    stamps = candles["bid"]["timestamp"]
    i, j = (int(stamps.searchsorted(t)) for t in (start, end))
    if i < 12 or j >= len(stamps) or not np.array_equal(
            stamps[i - 12:j + 1], np.arange(start - 12 * BAR_MS, end + BAR_MS, BAR_MS)):
        return None
    entry, exit_, stop, reason, exit_ms = order_prices(candles, rule, i, j)
    return dict(day=day.isoformat(), tag=rule.tag, pair=rule.pair, direction=-1,
                entry=entry, exit=exit_, stop=stop, reason=reason, entry_ms=start, exit_bar_ms=exit_ms,
                paper_move_bps=-log(float(candles["ask"]["open"][j]) / entry) * 1e4)


class Shadows:
    def __init__(self, feed, broker, root=ROOT, baseline=BASELINE, fx_seed=FX_SEED, archive=None):
        self.feed, self.broker = feed, broker
        self.archive = archive
        self.archive_bars = {name: {} for name in MARKETS}
        self.archive_rates = {}
        self.last_download = {}
        self.base_bars = {}
        for symbol, market in MARKETS.items():
            path, = (root / "download").glob(f"{market.instrument}-d1-bid-*.csv")
            self.base_bars[symbol], _ = load_bars(path, False)
        paths = list(root.glob("usdjpy-m5-bid-*.csv"))
        if len(paths) != 1:
            raise ValueError("Expected one historical USD/JPY bid file")
        self.base_jpy = jpy_closes(paths[0])
        self.base_end = min(max(bars) for bars in self.base_bars.values())
        rows = list(read_rows(baseline))
        self.first = date.fromisoformat(rows[0]["date"])
        self.through = date.fromisoformat(rows[-1]["date"])
        self.cash = float(rows[-1]["claude_only"])
        self.gemini_last = float(rows[-1]["gemini_one_position"])
        self.deposits = {date.fromisoformat(row["date"]): float(row["deposit_usd"]) for row in rows}
        self.factors = {}
        for name in ("claude_only", "gemini_one_position"):
            marks = [(date.fromisoformat(row["date"]), float(row[name])) for row in rows]
            self.factors[name] = deque((r for _, r in daily_return_factors(marks, self.deposits)), maxlen=60)
        token_free = json.loads(fx_seed.read_text())
        if datetime.fromisoformat(token_free["history_through_utc"]).date() != self.through:
            raise ValueError("Claude's safety seed and ranked replay must end on the same day")
        self.books = {tag: deque((row["net_bps"] for row in token_free["rules"][tag]["shadow_results"]),
                                 maxlen=rule.window) for tag, rule in SHORTS.items()}
        self.load_archive()

    def load_archive(self):
        if self.archive is None:
            return
        for name, market in MARKETS.items():
            for path in sorted(self.archive.glob(f"{market.instrument}-d1-bid-*.csv")):
                rows, _ = load_bars(path, False)
                self.archive_bars[name].update(rows)
        for path in sorted(self.archive.glob("usdjpy-m5-bid-*.csv")):
            self.archive_rates.update(jpy_closes(path))

    def ensure_day(self, day):
        """Fall back to the same published D1 archive used in research."""
        if day <= self.base_end or day in self.feed.completed or day.weekday() >= 5:
            return
        if all(day in bars for bars in self.archive_bars.values()):
            return
        if self.archive is not None and clock.monotonic() - self.last_download.get(day, -120) >= 60:
            self.last_download[day] = clock.monotonic()
            self.archive.mkdir(parents=True, exist_ok=True)
            requests = [
                (market.instrument, "d1", day, day + DAY) for name, market in MARKETS.items()
                if day not in self.archive_bars[name]
            ]
            requests.append(("usdjpy", "m5", day - DAY, day + DAY))
            cli = self.archive.parent / "history-tools/node_modules/dukascopy-node/dist/cli/index.js"
            for instrument, timeframe, start, end in requests:
                if not cli.is_file():
                    break
                try:
                    subprocess.run(
                        ["node", str(cli), "-i", instrument,
                         "-from", str(start), "-to", str(end), "-t", timeframe, "-f", "csv",
                         "--waf-mode", "off", "-dir", str(self.archive)],
                        stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=12, check=False,
                    )
                except (OSError, subprocess.TimeoutExpired):
                    pass
            self.load_archive()
        if not all(day in bars for bars in self.archive_bars.values()):
            raise PracticeUnavailable(f"Gemini completed UTC candles unavailable for {day}")

    def enabled(self, tag):
        book = self.books[tag]
        return len(book) < book.maxlen or sum(book) > 0

    def score(self):
        return tuple(prod(self.factors[name]) - 1 for name in ("claude_only", "gemini_one_position"))

    def gemini_inputs(self):
        historical = {
            symbol: original | {day: b for day, b in self.feed.bars[symbol].items()
                               if day > self.base_end and day.weekday() < 5 and b.high > b.low}
            | self.archive_bars[symbol]
            for symbol, original in self.base_bars.items()
        }
        return historical, self.base_jpy | self.feed.jpy | self.archive_rates

    def advance(self, through):
        while self.through < through:
            day = self.through + DAY
            self.ensure_day(day)
            signals, tapes, observed = [], {}, []
            for tag, rule in SHORTS.items():
                if not eligible_rule(tag, day):
                    continue
                tape = self.broker.candles(SYMBOLS[rule.pair], utc_start(day) - timedelta(hours=12),
                                           utc_start(day + DAY))
                signal = fx_shadow_signal(rule, day, tape)
                if signal is not None:
                    observed.append((tag, paper_return_bps(signal, rule.pair)))
                    if self.enabled(tag):
                        tapes[rule.pair] = tape
                        signals.append(signal)
            bars, rates = self.gemini_inputs()
            daily, _, _ = replay(bars, rates, self.first, day, starting_equity=3000,
                                 single_position=True, deposits=self.deposits)
            marked = daily[-1][1]
            engine = ClaudeReplay(tapes, {day: sorted(signals, key=lambda row: row["entry_ms"])})
            cash = self.cash + engine.run_day(day, self.cash, False)
            if not all(isfinite(x) and x > 0 for x in (cash, marked)):
                raise ValueError("Shadow account became invalid")
            self.factors["claude_only"].append(cash / self.cash)
            self.factors["gemini_one_position"].append(marked / self.gemini_last)
            self.cash, self.gemini_last = cash, marked
            for tag, outcome in observed:
                self.books[tag].append(outcome)
            self.through = day
