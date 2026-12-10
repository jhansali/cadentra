"""Measure stock quote returns after an upward QQQ move on historical SIP data."""

import argparse
from collections import deque
from collections.abc import Iterable, Iterator
from concurrent.futures import ProcessPoolExecutor
from dataclasses import asdict, dataclass
from datetime import date
from decimal import Decimal as D, ROUND_CEILING, ROUND_FLOOR
import json
from pathlib import Path
import sys

from .backtest import BPS, CENT, FRACTIONAL_SHARE_STEP, SECOND, ZERO, Policy, Quote, Session, slipped_price
from .research import ALPACA_RETAIL_EQUITY, FEE_FROM, FEE_SOURCE, FEE_THROUGH, SCENARIOS, iter_quotes, load_manifest, sha256


MS = SECOND // 1000
SIGNAL_STEP = 50 * MS
MAX_AGE = 500 * MS
BID_WAIT = 500 * MS
SIGNAL_BPS = D(5)
COOLDOWN_SECONDS = 32
EXIT_SECONDS = (1, 5, 30)
BUY_CAP = D("1000")


def snapshots(quotes: Iterable[Quote], checkpoints: Iterable[int], opened: int) -> Iterator[Quote | None]:
    """Read quotes through each checkpoint, without using a subsequent quote as that checkpoint's book."""
    tape = iter(quotes)
    quote = next(tape, None)
    latest = None
    for cutoff in checkpoints:
        while quote is not None and quote.event_ns <= cutoff:
            if quote.event_ns >= opened:
                if not quote.valid:
                    latest = None
                elif latest is None or quote.event_ns > latest.event_ns:
                    latest = quote
            quote = next(tape, None)
        yield latest if latest is not None and cutoff - latest.event_ns <= MAX_AGE else None


def qqq_signals(quotes: Iterable[Quote], opened: int, closed: int) -> list[int]:
    times = range(opened, closed - COOLDOWN_SECONDS * SECOND, SIGNAL_STEP)
    history: deque[D | None] = deque(maxlen=1 + SECOND // SIGNAL_STEP)
    signals = []
    next_allowed = opened
    was_above = False
    for cutoff, quote in zip(times, snapshots(quotes, times, opened)):
        midpoint = quote.midpoint if quote is not None else None
        history.append(midpoint)
        previous = history[0]
        above = (len(history) == history.maxlen and previous is not None and midpoint is not None
                 and (midpoint - previous) * BPS >= previous * SIGNAL_BPS)
        if above and not was_above and cutoff >= next_allowed:
            signals.append(cutoff)
            next_allowed = cutoff + COOLDOWN_SECONDS * SECOND
        was_above = above
    return signals


@dataclass(frozen=True, slots=True)
class Entry:
    price: D
    quantity: D
    ask: D
    midpoint: D


def eligible_signal_book(book: Quote, cutoff: int, feed_ms: int, policy: Policy) -> bool:
    return (
        cutoff + feed_ms * MS - book.event_ns <= MAX_AGE
        and (book.ask - book.bid) / book.midpoint * BPS <= policy.max_spread_bps
        and book.bid >= policy.min_price
        and min(book.ask_size, book.bid_size) >= policy.min_displayed_shares
    )


def entry_fill(market: Quote | None, limit: D, policy: Policy) -> Entry | None:
    if market is None:
        return None
    price = slipped_price(market.ask, 1, policy.slippage_bps)
    if price > limit:
        return None
    # Reserve at the limit; a small displayed ask can fill only part of the intended lot.
    desired = BUY_CAP / limit
    quantity = min(desired, market.ask_size * policy.participation).quantize(FRACTIONAL_SHARE_STEP, rounding=ROUND_FLOOR)
    return Entry(price, quantity, market.ask, market.midpoint) if quantity > ZERO else None


@dataclass(slots=True)
class MidpointOutcome:
    observed: int = 0
    followed: int = 0
    total_bps: D = ZERO
    def observe(self, before: Quote | None, after: Quote | None) -> None:
        if before is not None and after is not None:
            change = (after.midpoint / before.midpoint - 1) * BPS
            self.observed += 1
            self.followed += change > ZERO
            self.total_bps += change


@dataclass(slots=True)
class ExecutionOutcome:
    priced: int = 0
    profitable: int = 0
    total_net: D = ZERO
    total_midpoint_pnl: D = ZERO
    total_spread: D = ZERO
    total_slippage: D = ZERO
    total_fees: D = ZERO

    def exit(self, entry: Entry, market: Quote | None, policy: Policy) -> None:
        if market is None or market.bid_size * policy.participation < entry.quantity:
            return
        price = slipped_price(market.bid, -1, policy.slippage_bps)
        sales = price * entry.quantity
        fees = ALPACA_RETAIL_EQUITY.charge(sales, entry.quantity, 2 * entry.quantity)
        net = sales - entry.price * entry.quantity - fees
        self.priced += 1
        self.profitable += net > ZERO
        self.total_net += net
        self.total_midpoint_pnl += (market.midpoint - entry.midpoint) * entry.quantity
        self.total_spread += (entry.ask - entry.midpoint + market.midpoint - market.bid) * entry.quantity
        self.total_slippage += (entry.price - entry.ask + market.bid - price) * entry.quantity
        self.total_fees += fees

    def summary(self, entries: int) -> dict:
        return dict(
            priced=self.priced, profitable=self.profitable, exits_unpriced=entries - self.priced,
            mean_net_usd=self.total_net / self.priced if self.priced else None,
            sum_net_usd=self.total_net,
            sum_quote_midpoint_pnl_usd=self.total_midpoint_pnl,
            sum_spread_usd=self.total_spread, sum_slippage_usd=self.total_slippage,
            sum_fees_usd=self.total_fees,
        )


def study_symbol(quotes: Iterable[Quote], signals: list[int], opened: int, *,
                 compare_bid: bool = False, closed: int | None = None) -> dict:
    horizons = {seconds: seconds * SECOND for seconds in EXIT_SECONDS}
    entry_offsets = {}
    offsets = {0, *horizons.values()}
    for case, (policy, feed_ms) in SCENARIOS.items():
        arrival = (policy.latency_ms + feed_ms) * MS
        model_offsets = {"execution": (arrival,)}
        if compare_bid:
            model_offsets["bid_limit_execution"] = tuple(range(arrival, arrival + BID_WAIT + 1, SIGNAL_STEP))
        entry_offsets[case] = model_offsets
        for candidates in model_offsets.values():
            offsets.update(candidates)
            offsets.update(entry + horizon + policy.latency_ms * MS
                           for entry in candidates for horizon in horizons.values())
    # A delayed 30-second exit can overlap the next signal's checkpoints.
    checkpoints = sorted({signal + offset for signal in signals for offset in offsets
                          if closed is None or signal + offset < closed})
    books = dict(zip(checkpoints, snapshots(quotes, checkpoints, opened)))
    movements = {seconds: MidpointOutcome() for seconds in horizons}
    executions = {
        (case, model): {seconds: ExecutionOutcome() for seconds in horizons}
        for case, models in entry_offsets.items() for model in models
    }
    attempts = dict.fromkeys(SCENARIOS, 0)
    entry_counts = dict.fromkeys(executions, 0)
    for signal in signals:
        signal_book = books.get(signal)
        for seconds, horizon in horizons.items():
            movements[seconds].observe(signal_book, books.get(signal + horizon))
        if signal_book is None:
            continue
        for case, (policy, feed_ms) in SCENARIOS.items():
            if not eligible_signal_book(signal_book, signal, feed_ms, policy):
                continue
            attempts[case] += 1
            ask_limit = (signal_book.ask * (1 + policy.entry_limit_bps / BPS)).quantize(CENT, rounding=ROUND_CEILING)
            for model, candidates in entry_offsets[case].items():
                limit = ask_limit if model == "execution" else signal_book.bid
                for offset in candidates:
                    filled_at = signal + offset
                    fill = entry_fill(books.get(filled_at), limit, policy)
                    if fill is None:
                        continue
                    entry_counts[case, model] += 1
                    for seconds, horizon in horizons.items():
                        exit_at = filled_at + horizon + policy.latency_ms * MS
                        executions[case, model][seconds].exit(fill, books.get(exit_at), policy)
                    break
    report = {
        "price_response": {
            seconds: dict(observations=s.observed, up=s.followed,
                          mean_bps=s.total_bps / s.observed if s.observed else None)
            for seconds, s in movements.items()
        },
    }
    for (case, model), per_horizon in executions.items():
        entries = entry_counts[case, model]
        report.setdefault(model, {})[case] = dict(
            entries=entries, attempts=attempts[case],
            horizons={seconds: outcome.summary(entries) for seconds, outcome in per_horizon.items()},
        )
    return report


def run_session(task: tuple[str, Session, dict[str, Path], bool]) -> dict:
    split, session, paths, compare_bid = task
    signals = qqq_signals(iter_quotes(paths["QQQ"], 0, "QQQ"), session.open_ns, session.close_ns)
    stocks = {
        symbol: study_symbol(iter_quotes(paths[symbol], 0, symbol), signals, session.open_ns,
                             compare_bid=compare_bid, closed=session.close_ns)
        for symbol in sorted(session.universe)
    }
    return dict(date=session.day.isoformat(), split=split, signal_count=len(signals), signal_ns=signals, stocks=stocks)


def print_session(day: dict, compare_bid: bool) -> None:
    print(f"{day['date']} {day['split']}: {day['signal_count']} QQQ signals, {len(day['stocks'])} stocks", flush=True)
    models = {"execution": "ask"}
    if compare_bid:
        models["bid_limit_execution"] = "bid 500 ms"
    for case in SCENARIOS:
        for model, label in models.items():
            results = [stock[model][case] for stock in day["stocks"].values()]
            segments = [case]
            if compare_bid:
                attempts = sum(row["attempts"] for row in results)
                entries = sum(row["entries"] for row in results)
                segments.extend((label, f"{entries}/{attempts} entries filled"))
            for horizon in EXIT_SECONDS:
                rows = [row["horizons"][horizon] for row in results]
                count = sum(row["priced"] for row in rows)
                total = sum(row["sum_net_usd"] for row in rows)
                unit_net = f"{total / count:+.3f} USD" if count else "n/a"
                segments.append(f"{horizon}s: {count} priced, {unit_net} per trade")
            print(f"  {' | '.join(segments)}", flush=True)


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("manifest", type=Path)
    parser.add_argument("--holdout-start", type=date.fromisoformat, required=True)
    parser.add_argument("--freeze-research-fees", action="store_true")
    parser.add_argument("--compare-bid", action="store_true",
                        help="Compare the original ask entry with a fixed bid limit resting for 500 ms")
    parser.add_argument("--workers", type=int, choices=range(1, 5), default=1)
    parser.add_argument("--output", type=Path, required=True)
    args = parser.parse_args()
    if args.output.exists():
        parser.error("Output path already exists")
    try:
        manifest, windows = load_manifest(args.manifest, args.holdout_start, freeze_fees=args.freeze_research_fees)
        if (manifest["feed"] != "sip" or manifest.get("opening_minutes", 0) is not None
                or manifest.get("benchmark_edge_seconds", 0) is not None):
            raise ValueError("Use a full-session SIP manifest downloaded with --full-qqq")
        tasks = [(split, session, paths, args.compare_bid)
                 for split, rows in windows.items() for session, paths in rows]
        if any(not isinstance(paths, dict) or "QQQ" not in paths for _, _, paths, _ in tasks):
            raise ValueError("Expected separate stock and QQQ quote files per session")
        report = dict(
            feed="sip", manifest_sha256=sha256(args.manifest), holdout_start=args.holdout_start.isoformat(),
            implementation_sha256={name: sha256(Path(__file__).with_name(name))
                                   for name in ("qqq_lead_lag.py", "research.py", "backtest.py")},
            fee_schedule=asdict(ALPACA_RETAIL_EQUITY), fee_source=FEE_SOURCE,
            fee_verified_window=[FEE_FROM.isoformat(), FEE_THROUGH.isoformat()],
            fee_dates_outside_verified_window=[s.day.isoformat() for _, s, _, _ in tasks
                                               if not FEE_FROM <= s.day <= FEE_THROUGH],
            signal=dict(lookback_seconds=1, upward_move_bps=SIGNAL_BPS, sample_interval_ms=SIGNAL_STEP // MS,
                        cooldown_seconds=COOLDOWN_SECONDS),
            max_quote_age_ms=MAX_AGE // MS, buy_cap_usd=BUY_CAP, horizons_seconds=EXIT_SECONDS,
            scenarios={key: dict(feed_delay_ms=lag, order_latency_ms=policy.latency_ms,
                                slippage_bps=policy.slippage_bps, participation=policy.participation,
                                entry_limit_bps=policy.entry_limit_bps, entry_max_spread_bps=policy.max_spread_bps)
                       for key, (policy, lag) in SCENARIOS.items()},
            assumptions=[
                "Midpoint response starts at the QQQ signal. Executable holds start at entry, with order delay added to the exit.",
                "Entry and exit quotes are top-of-book snapshots. Exit sizes too small for the entry quantity are unpriced.",
                "The study models each stock and horizon independently with standalone fees per round trip.",
                "Results are conditional quote observations without a shared portfolio or order-book queue simulation.",
                "Cost breakdowns cover priced exits. Spread and slippage are measured against each fill checkpoint's book.",
            ],
            sessions=[],
        )
        if args.compare_bid:
            report["bid_limit_model"] = dict(
                limit="signal-time bid", wait_ms=BID_WAIT // MS, check_interval_ms=SIGNAL_STEP // MS,
                fill_rule="First fresh snapshot through expiry where the slipped ask is at or below the fixed bid limit",
                quantity_rule="Same displayed ask participation cap as ask entry; partial fills count as entries",
            )
        with ProcessPoolExecutor(max_workers=args.workers) as pool:
            results = map(run_session, tasks) if args.workers == 1 else pool.map(run_session, tasks)
            for day in results:
                report["sessions"].append(day)
                print_session(day, args.compare_bid)
        args.output.parent.mkdir(parents=True, exist_ok=True)
        with args.output.open("x") as output:
            json.dump(report, output, default=str, indent=2)
            output.write("\n")
    except (OSError, KeyError, ValueError, ArithmeticError) as error:
        sys.exit(str(error))


if __name__ == "__main__":
    main()
