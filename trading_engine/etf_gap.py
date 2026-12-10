"""Measure QQQ/QQQM price gaps and hypothetical two-leg execution from SIP quotes."""

import argparse
from collections import deque
from collections.abc import Iterable
from dataclasses import asdict, dataclass, field
from datetime import date
from decimal import Decimal as D, ROUND_FLOOR
from heapq import merge
import json
from pathlib import Path
from statistics import median
import sys

from .alpaca_history import file_digest
from .backtest import FRACTIONAL_SHARE_STEP, SECOND, Policy, Quote, slipped_price, timestamp_ns
from .research import ALPACA_RETAIL_EQUITY, FEE_FROM, FEE_SOURCE, FEE_THROUGH, SCENARIOS, iter_quotes, quote_order


SYMBOLS = ("QQQ", "QQQM")
MS = SECOND // 1000
MINUTE = 60 * SECOND
GRID_MS = 50
MAX_AGE_MS = 500
CALIBRATION_MINUTES = 30
MIN_CALIBRATION_SAMPLES = 15
NOTIONAL_PER_LEG = D("1500")
EXIT_SECONDS = (1, 5, 30)
Pair = tuple[Quote, Quote]
Book = tuple[Quote | None, Quote | None]
Quantities = tuple[D, D]


def quote_grid(quotes: Iterable[Quote], opened: int, closed: int):
    """Sample the latest eligible quotes by their source timestamps."""
    tape = iter(quotes)
    quote = next(tape, None)
    book: dict[str, Quote] = {}
    for now in range(opened, closed, GRID_MS * MS):
        while quote is not None and quote.event_ns <= now:
            if quote.event_ns >= opened:
                previous = book.get(quote.symbol)
                if not quote.valid:
                    book.pop(quote.symbol, None)
                elif previous is None or quote.event_ns > previous.event_ns:
                    book[quote.symbol] = quote
            quote = next(tape, None)
        yield now, (book.get(SYMBOLS[0]), book.get(SYMBOLS[1]))


def fresh_pair(book: Book, now: int) -> Pair | None:
    first, second = book
    if (first is not None and second is not None
            and now - min(first.event_ns, second.event_ns) <= MAX_AGE_MS * MS):
        return first, second
    return None


@dataclass(frozen=True, slots=True)
class Cross:
    buy: D
    sell: D


def cross(pair: Pair, quantities: Quantities, buy_index: int, policy: Policy) -> Cross | None:
    sell_index = 1 - buy_index
    bid = pair[sell_index]
    ask = pair[buy_index]
    bought, sold = quantities[buy_index], quantities[sell_index]
    if ask.ask_size * policy.participation < bought or bid.bid_size * policy.participation < sold:
        return None
    return Cross(
        slipped_price(ask.ask, 1, policy.slippage_bps) * bought,
        slipped_price(bid.bid, -1, policy.slippage_bps) * sold,
    )


def pair_fees(sell_notional: D, quantities: Quantities) -> D:
    shares = sum(quantities)
    return ALPACA_RETAIL_EQUITY.charge(sell_notional, shares, 2 * shares)


def gap_direction(pair: Pair, sizes: Quantities, policy: Policy) -> int | None:
    """Return the cheaper leg index if convergence could cover all four fills."""
    gap = pair[0].midpoint * sizes[0] - pair[1].midpoint * sizes[1]
    spread_floor = sum((q.ask - q.bid) * size for q, size in zip(pair, sizes))
    if abs(gap) <= spread_floor:
        return None
    forward = cross(pair, sizes, 0, policy)
    reverse = cross(pair, sizes, 1, policy)
    if forward is None or reverse is None:
        return None
    sales = forward.sell + reverse.sell
    friction = forward.buy + reverse.buy - sales + pair_fees(sales, sizes)
    if abs(gap) > friction:
        return 1 if gap > 0 else 0
    return None


@dataclass(slots=True)
class Markouts:
    priced: int = 0
    profitable: int = 0
    total_net: D = D(0)

    def record(self, net: D) -> None:
        self.priced += 1
        self.profitable += net > 0
        self.total_net += net

    def summary(self, entries: int) -> dict:
        return dict(priced=self.priced, profitable=self.profitable, unavailable=entries - self.priced,
                    mean_net_usd=self.total_net / self.priced if self.priced else None)


@dataclass(slots=True)
class GapStudy:
    policy: Policy
    calibration: list[Pair] = field(default_factory=list)
    scale: D | None = None
    sizes: Quantities | None = None
    sampled: int = 0
    usable: int = 0
    episodes: int = 0
    longest_ms: int = 0
    survived_latency: int = 0
    entries: int = 0
    active: tuple[int, int] | None = None
    exits: dict[int, list[tuple[int, int, Cross]]] = field(default_factory=dict)
    markouts: dict[int, Markouts] = field(default_factory=lambda: {time: Markouts() for time in EXIT_SECONDS})

    def calibrate(self) -> None:
        if len(self.calibration) < MIN_CALIBRATION_SAMPLES:
            return
        self.scale = median(a.midpoint / b.midpoint for a, b in self.calibration)
        first = NOTIONAL_PER_LEG / median(a.midpoint for a, _ in self.calibration)
        self.sizes = (
            first.quantize(FRACTIONAL_SHARE_STEP, rounding=ROUND_FLOOR),
            (first * self.scale).quantize(FRACTIONAL_SHARE_STEP, rounding=ROUND_FLOOR),
        )

    def observe(self, now: int, seen: Pair | None, market: Pair | None) -> None:
        self.sampled += 1
        self.usable += seen is not None
        sizes = self.sizes
        if sizes is None:
            return
        for horizon, buy_index, entry in self.exits.pop(now, ()):
            closing = cross(market, sizes, 1 - buy_index, self.policy) if market is not None else None
            if closing is not None:
                sales = entry.sell + closing.sell
                net = sales - entry.buy - closing.buy - pair_fees(sales, sizes)
                self.markouts[horizon].record(net)

        direction = gap_direction(seen, sizes, self.policy) if seen is not None else None
        if direction is None:
            self.active = None
            return
        if self.active is None or self.active[1] != direction:
            self.active = now, direction
            self.episodes += 1
        duration_ms = (now - self.active[0]) // MS
        self.longest_ms = max(self.longest_ms, duration_ms)
        if duration_ms != self.policy.latency_ms:
            return
        self.survived_latency += 1
        if market is None or gap_direction(market, sizes, self.policy) != direction:
            return
        entry = cross(market, sizes, direction, self.policy)
        assert entry is not None
        self.entries += 1
        for horizon in self.markouts:
            arrival = now + horizon * SECOND + self.policy.latency_ms * MS
            self.exits.setdefault(arrival, []).append((horizon, direction, entry))

    def summary(self) -> dict:
        return dict(calibration_samples=len(self.calibration), qqq_to_qqqm_scale=self.scale,
                    quantity_by_symbol=dict(zip(SYMBOLS, self.sizes)) if self.sizes else None,
                    sampled=self.sampled, usable=self.usable, gap_episodes=self.episodes,
                    longest_sampled_gap_ms=self.longest_ms, survived_latency=self.survived_latency,
                    arrival_qualified_entries=self.entries,
                    markouts={time: stats.summary(self.entries) for time, stats in self.markouts.items()})


def study_session(quotes: Iterable[Quote], opened: int, closed: int) -> dict[str, dict]:
    studies = {name: GapStudy(policy) for name, (policy, _) in SCENARIOS.items()}
    lags = {name: lag // GRID_MS for name, (_, lag) in SCENARIOS.items()}
    assert all(lag % GRID_MS == policy.latency_ms % GRID_MS == 0 for policy, lag in SCENARIOS.values())
    history = deque([(None, None)] * max(lags.values()), maxlen=max(lags.values()) + 1)
    calibration_end = opened + CALIBRATION_MINUTES * MINUTE
    for now, book in quote_grid(quotes, opened, closed):
        history.append(book)
        market = fresh_pair(book, now)
        for name, study in studies.items():
            age = now - opened
            seen = fresh_pair(history[-1 - lags[name]], now)
            if now <= calibration_end:
                if age > 0 and age % MINUTE == 0 and seen is not None:
                    study.calibration.append(seen)
                if now == calibration_end:
                    study.calibrate()
            else:
                study.observe(now, seen, market)
    return {name: study.summary() for name, study in studies.items()}


def run(manifest_path: Path) -> dict:
    manifest = json.loads(manifest_path.read_text())
    if (manifest.get("feed") != "sip" or manifest.get("size_unit") != "shares"
            or manifest.get("opening_minutes", 0) is not None or manifest.get("benchmark_edge_seconds", 0) is not None):
        raise ValueError("Expected a full-session SIP manifest created with --full-qqq")
    reports = []
    previous = None
    for row in manifest["sessions"]:
        day = date.fromisoformat(row["date"])
        if not FEE_FROM <= day <= FEE_THROUGH or (previous is not None and day <= previous):
            raise ValueError(f"Out-of-order session or date outside the verified fee window: {day}")
        previous = day
        opened, closed = timestamp_ns(row["open"]), timestamp_ns(row["close"])
        files = row["files"]
        if opened + CALIBRATION_MINUTES * MINUTE >= closed:
            raise ValueError(f"Session too short for the opening calibration on {day}")
        if len(files) != 2 or {item["symbol"] for item in files} != set(SYMBOLS):
            raise ValueError(f"Expected exactly QQQ and QQQM quote streams on {day}")
        streams = []
        for item in files:
            snapshot = manifest_path.parent / item["file"]
            if file_digest(snapshot) != item["sha256"] or row["quote_counts"][item["symbol"]] <= 0:
                raise ValueError(f"Missing quotes or checksum mismatch for {day} {item['symbol']}")
            streams.append(iter_quotes(snapshot, 0, item["symbol"]))
        result = study_session(merge(*streams, key=quote_order), opened, closed)
        reports.append(dict(date=day.isoformat(), quote_counts=row["quote_counts"], scenarios=result))
        for name, stats in result.items():
            print(f"{day} {name}: {stats['gap_episodes']} qualifying gaps, "
                  f"{stats['survived_latency']} lasted to arrival, {stats['arrival_qualified_entries']} passed arrival checks, "
                  f"{stats['markouts'][5]['profitable']}/{stats['markouts'][5]['priced']} positive at 5s "
                  f"({stats['calibration_samples']} opening samples)", flush=True)
    if not reports:
        raise ValueError("Expected at least one session")
    return dict(
        feed="sip", symbols=SYMBOLS, manifest_sha256=file_digest(manifest_path),
        study_sha256=file_digest(Path(__file__)), opening_calibration_minutes=CALIBRATION_MINUTES,
        minimum_calibration_samples=MIN_CALIBRATION_SAMPLES, sample_interval_ms=GRID_MS,
        max_quote_age_ms=MAX_AGE_MS, calibration_notional_per_leg_usd=NOTIONAL_PER_LEG,
        exit_horizons_seconds=EXIT_SECONDS, fee_schedule=asdict(ALPACA_RETAIL_EQUITY), fee_source=FEE_SOURCE,
        cost_scenarios={name: dict(feed_delay_ms=lag, order_latency_ms=policy.latency_ms,
                                   slippage_bps=policy.slippage_bps, participation=policy.participation)
                        for name, (policy, lag) in SCENARIOS.items()},
        limitations=[
            "Opening median midpoint ratio estimates relative prices without using fund NAV",
            "Grid sampling can miss shorter gaps and interruptions between samples",
            "Paired top-of-book prices are a proxy; there are no broker orders, modeled locate or borrow fees, or fill guarantees",
            "Entry and scheduled exit quote checks include modeled order latency and use source-timestamp quotes at arrival",
            "Overlapping hypothetical entries are independent observations, not portfolio returns",
        ],
        sessions=reports,
    )


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("manifest", type=Path)
    parser.add_argument("--output", type=Path, required=True)
    args = parser.parse_args()
    if args.output.exists():
        parser.error("Output path already exists")
    try:
        report = run(args.manifest)
        args.output.parent.mkdir(parents=True, exist_ok=True)
        with args.output.open("x") as output:
            json.dump(report, output, default=str, indent=2)
            output.write("\n")
    except (OSError, KeyError, ValueError, ArithmeticError) as error:
        sys.exit(str(error))


if __name__ == "__main__":
    main()
