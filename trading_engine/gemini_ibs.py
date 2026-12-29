"""Research replay of Revelio's Gemini daily IBS strategy on New York-close candles."""

import argparse
import csv
import json
from collections import deque
from dataclasses import asdict, dataclass
from datetime import UTC, date, datetime, time, timedelta
from hashlib import file_digest
from math import isfinite
from pathlib import Path
from zoneinfo import ZoneInfo


DAY = timedelta(days=1)
STARTING_EQUITY = 10_000.0
RISK_FRACTION = 0.035 * 2.29
SIZE_LIMIT = 3.0 * 2.29
LEVERAGE_LIMIT = 30.0
FINANCING_PER_DAY = 0.0001
MS_PER_DAY = 86_400_000
EPOCH = date(1970, 1, 1)
NY = ZoneInfo("America/New_York")


@dataclass(frozen=True)
class Market:
    instrument: str
    spread: float
    commission_per_unit: float
    triple_weekday: int


MARKETS = {
    "US500": Market("usa500idxusd", 0.00006, 0.0, 4),
    "JP225": Market("jpnidxjpy", 0.00006, 0.0, 4),
    "XAUUSD": Market("xauusd", 0.00002, 0.03, 2),
}


@dataclass(frozen=True)
class Bar:
    open: float
    high: float
    low: float
    close: float


@dataclass(frozen=True)
class Signal:
    day: date
    stop: float
    size_at_cap: bool


@dataclass
class Trade:
    market: str
    signal_day: date
    entry_day: date
    entry: float
    stop: float
    units: float
    entry_notional_usd: float
    spread_usd: float
    commission_usd: float
    financing_usd: float = 0.0
    bars_held: int = 0
    next_exit: str = ""
    exit_day: date | None = None
    exit: float | None = None
    exit_reason: str = ""
    net_usd: float | None = None


NY_CANDLES = Path("runs/gemini-ny-2012-2026/candles.csv")
ROLL = time(17)


def session_day(stamp):
    local = stamp.astimezone(NY)
    return local.date() + DAY if local.time() >= ROLL else local.date()


def cutoff(day):
    return datetime.combine(day, ROLL, NY).astimezone(UTC)


def session_open(day):
    # Observed JForex reopening after the daily maintenance break.
    return datetime.combine(day - DAY, time(18), NY).astimezone(UTC)


def load_ny_bars(path):
    """Session-ending dates from reconstructed New York bid candles."""
    series = {name: {} for name in MARKETS}
    for row in read_rows(path):
        name, day = row["market"], date.fromisoformat(row["date"])
        if name not in series or day.weekday() >= 5 or day in series[name]:
            raise ValueError(f"Invalid or duplicate New York session {name} {day}")
        bar = Bar(*(float(row[key]) for key in ("open", "high", "low", "close")))
        if not (0 < bar.low <= min(bar.open, bar.close) <= max(bar.open, bar.close)
                <= bar.high < float("inf")):
            raise ValueError(f"Invalid New York candle {name} {day}")
        if bar.high > bar.low:
            series[name][day] = bar
    if not all(series.values()):
        raise ValueError("Missing New York market history")
    return series


def load_bars(path, include_sundays):
    bars = {}
    count = dict(rows=0, flat=0, weekend=0, retained=0)
    previous_day = date.min
    for row in read_rows(path):
        days, remainder = divmod(int(row["timestamp"]), MS_PER_DAY)
        day = EPOCH + days * DAY
        bar = Bar(*(float(row[k]) for k in ("open", "high", "low", "close")))
        if (remainder or day <= previous_day
                or any(not isfinite(v) or v <= 0 for v in asdict(bar).values())
                or not (bar.low <= min(bar.open, bar.close) <= max(bar.open, bar.close) <= bar.high)):
            raise ValueError(f"Invalid daily bar in {path} for {day}")
        previous_day = day
        count["rows"] += 1
        if bar.low == bar.high:
            count["flat"] += 1
        elif day.weekday() == 5 or (day.weekday() == 6 and not include_sundays):
            count["weekend"] += 1
        else:
            bars[day] = bar
    count["retained"] = len(bars)
    return bars, count


def read_rows(path):
    with path.open(newline="") as source:
        yield from csv.DictReader(source)


def jpy_closes(path):
    """Use the last USD/JPY bid as of 17:00 New York, effective for the following session."""
    rates = {}
    last_timestamp = -1
    for row in read_rows(path):
        stamp = int(row["timestamp"])
        if stamp <= last_timestamp:
            raise ValueError(f"Unsorted USD/JPY timestamps in {path}")
        last_timestamp = stamp
        day, intraday = divmod(stamp, MS_PER_DAY)
        if not 75_600_000 <= intraday < 79_200_000:
            continue
        local = datetime.fromtimestamp(stamp / 1000, UTC).astimezone(NY)
        if local.weekday() < 5 and local.time() == time(16, 55):
            price = float(row["close"])
            if not isfinite(price) or price <= 0:
                raise ValueError(f"Invalid USD/JPY rate on {local.date()}")
            rates[local.date() + DAY] = 1 / price
    return rates


def replay(bars, rate_updates, start, end, *, starting_equity=STARTING_EQUITY,
           single_position=False, reserve_day=None, intraday_replay=None, deposits=None):
    cash = starting_equity
    pending, prices, positions = {}, {}, {}
    last_close = {}
    true_ranges = {name: deque(maxlen=20) for name in MARKETS}
    trades, daily = [], []
    rejected = leverage_cuts = 0
    position_skips = reservation_skips = 0
    peak_entry_leverage = 0.0
    jpy = None
    dead = False

    def fx(name):
        if name != "JP225":
            return 1.0
        if jpy is None:
            raise ValueError(f"Missing causal JPY rate on {day}")
        return jpy

    def equity():
        return cash + sum(t.units * (prices[n] - t.entry) * fx(n) for n, t in positions.items())

    def close(name, bid, reason):
        nonlocal cash
        trade = positions.pop(name)
        gross = trade.units * (bid - trade.entry) * fx(name)
        cash += gross
        trade.exit_day, trade.exit, trade.exit_reason = day, bid, reason
        trade.net_usd = gross - trade.commission_usd - trade.financing_usd

    def wipeout():
        nonlocal cash, dead
        for name in list(positions):
            close(name, prices[name], "account_depleted")
        pending.clear()
        cash = 0.0
        dead = True

    first = min(start, min(min(series) for series in bars.values()))
    for offset in range((end - first).days + 1):
        day = first + offset * DAY
        jpy = rate_updates.get(day, jpy)
        session = {n: series[day] for n, series in bars.items() if day in series}
        if deposits is not None and day >= start:
            cash += deposits.get(day, 0.0)
        if day >= start and not dead:
            prices.update((n, b.open) for n, b in session.items())
            for name, bar in session.items():
                trade = positions.get(name)
                if trade and (trade.next_exit or bar.open <= trade.stop):
                    close(name, bar.open, trade.next_exit or "gap_stop")
            if equity() <= 0:
                wipeout()
            for name, bar in session.items():
                if name not in pending:
                    continue
                signal = pending.pop(name)
                if single_position and positions:
                    position_skips += 1
                    continue
                if reserve_day is not None and reserve_day(day):
                    reservation_skips += 1
                    continue
                market = MARKETS[name]
                rate = fx(name)
                available = equity()
                spread = bar.open * market.spread
                ask = bar.open + spread
                if available <= 0 or (not signal.size_at_cap and ask <= signal.stop):
                    rejected += 1
                    continue
                units = (available * SIZE_LIMIT / (ask * rate) if signal.size_at_cap
                         else available * RISK_FRACTION / ((ask - signal.stop) * rate))
                gross = sum(t.units * prices[n] * fx(n) for n, t in positions.items())
                entry_cost = spread * rate + market.commission_per_unit
                capacity = (LEVERAGE_LIMIT * available - gross) / (
                    bar.open * rate + LEVERAGE_LIMIT * entry_cost
                )
                if capacity <= 0:
                    rejected += 1
                    continue
                if units > capacity:
                    leverage_cuts += 1
                    units = capacity
                trade = Trade(name, signal.day, day, ask, signal.stop, units, units * ask * rate,
                              units * spread * rate, units * market.commission_per_unit)
                cash -= trade.commission_usd
                positions[name] = trade
                trades.append(trade)
                leverage = (gross + units * bar.open * rate) / equity()
                if leverage > LEVERAGE_LIMIT + 1e-9:
                    raise AssertionError("Entry exceeded contest leverage limit")
                peak_entry_leverage = max(peak_entry_leverage, leverage)
            if intraday_replay is not None:
                # An unresolved D1 position owns the budget until its close can
                # be known. The current low cannot free funds for an FX entry.
                cash += intraday_replay(day, cash, bool(positions))
            # The D1 low can trigger a stop, but gives no time of day. A stopped trade
            # is assumed closed before financing. Surviving positions use known open bids.
            for name, bar in session.items():
                trade = positions.get(name)
                if trade and bar.low <= trade.stop:
                    close(name, min(bar.open, trade.stop),
                          "gap_stop" if bar.open <= trade.stop else "intraday_stop")
            if day.weekday() < 5:
                for name, trade in positions.items():
                    multiple = 3 if day.weekday() == MARKETS[name].triple_weekday else 1
                    cost = multiple * FINANCING_PER_DAY * trade.units * prices[name] * fx(name)
                    trade.financing_usd += cost
                    cash -= cost
            prices.update((n, b.close) for n, b in session.items())
            if equity() <= 0:
                wipeout()
        if day >= start:
            daily.append((day, equity()))
        for name, bar in session.items():
            ranges = true_ranges[name]
            if name in last_close:
                previous = last_close[name]
                ranges.append(max(bar.high, previous) - min(bar.low, previous))
            last_close[name] = bar.close
            if day < start or dead or len(ranges) < 20:
                continue
            ibs = (bar.close - bar.low) / (bar.high - bar.low)
            momentum = name == "XAUUSD"
            trade = positions.get(name)
            if trade:
                trade.bars_held += 1
                if (ibs < 0.5 if momentum else ibs > 0.5):
                    trade.next_exit = "ibs_exit"
                elif trade.bars_held >= 2:
                    trade.next_exit = "time_exit"
            elif (ibs > 0.8 if momentum else ibs < 0.2):
                distance = 2.5 * sum(ranges) / len(ranges)
                stop = bar.close - distance
                if stop > 0 and distance > 0:
                    pending[name] = Signal(day, stop, RISK_FRACTION * bar.close / distance > SIZE_LIMIT)
    diagnostics = dict(rejected=rejected, leverage_cuts=leverage_cuts,
                       peak_entry_leverage=peak_entry_leverage, depleted=dead)
    if single_position:
        diagnostics.update(gemini_position_skips=position_skips,
                           gemini_reservation_skips=reservation_skips)
    return daily, trades, diagnostics


def record_csv(path, fields, rows):
    with path.open("x", newline="") as output:
        writer = csv.writer(output)
        writer.writerow(fields)
        writer.writerows(rows)


def evaluate(daily, trades, *, starting_equity=STARTING_EQUITY):
    peak = starting_equity
    drawdown = 0.0
    previous_end = starting_equity
    annual_ends = {}
    for day, equity in daily:
        peak = max(peak, equity)
        drawdown = max(drawdown, 1 - equity / peak)
        annual_ends[day.year] = equity
    yearly = {}
    for year, ending in annual_ends.items():
        yearly[year] = 100 * (ending / previous_end - 1) if previous_end else None
        previous_end = ending
    summary = dict(
        ending_usd=daily[-1][1], return_pct=100 * (daily[-1][1] / starting_equity - 1),
        daily_drawdown_pct=100 * drawdown, trades=len(trades),
        closed_trades=sum(t.exit_day is not None for t in trades),
        spread_usd=sum(t.spread_usd for t in trades), commission_usd=sum(t.commission_usd for t in trades),
        financing_usd=sum(t.financing_usd for t in trades),
    )
    return yearly, summary


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    inputs = parser.add_mutually_exclusive_group()
    inputs.add_argument("--daily-dir", type=Path, help="Explicit legacy UTC comparison")
    inputs.add_argument("--ny-candles", type=Path, default=NY_CANDLES)
    parser.add_argument("--jpy-bid", type=Path, required=True)
    parser.add_argument("--spy-nav", type=Path, required=True, help="CSV with date,nav,distribution")
    parser.add_argument("--start", type=date.fromisoformat, default=date(2012, 1, 1))
    parser.add_argument("--end", type=date.fromisoformat, required=True)
    parser.add_argument("--include-sundays", action="store_true")
    parser.add_argument("--output", type=Path, required=True)
    args = parser.parse_args()
    if args.start > args.end:
        parser.error("--start must be on or before --end")

    bars, coverage, sources = {}, {}, {"usd_jpy": args.jpy_bid, "spy": args.spy_nav}
    if not args.daily_dir:
        if args.include_sundays:
            parser.error("--include-sundays requires legacy --daily-dir")
        bars = load_ny_bars(args.ny_candles)
        sources["ny_candles"] = args.ny_candles
        coverage = {name: dict(retained=len(rows)) for name, rows in bars.items()}
    else:
        for name, market in MARKETS.items():
            matches = list(args.daily_dir.glob(f"{market.instrument}-d1-bid-*.csv"))
            if len(matches) != 1:
                raise ValueError(f"Expected one {market.instrument} daily file, found {matches}")
            sources[name] = matches[0]
            bars[name], coverage[name] = load_bars(matches[0], args.include_sundays)
    for name in MARKETS:
        if max(bars[name]) < args.end:
            raise ValueError(f"{name} does not cover the requested ending date")
    daily, trades, diagnostics = replay(bars, jpy_closes(args.jpy_bid), args.start, args.end)
    nav = {date.fromisoformat(r["date"]): (float(r["nav"]), float(r["distribution"]))
           for r in read_rows(args.spy_nav)}
    if args.end not in nav:
        raise ValueError("SPY NAV is missing for the ending date")
    previous = nav[max(d for d in nav if d < args.start)][0]
    benchmark = STARTING_EQUITY
    spy = []
    for day, _ in daily:
        if day in nav:
            close, distribution = nav[day]
            benchmark *= (close + distribution) / previous
            previous = close
        spy.append((day, benchmark))

    gemini_years, gemini_summary = evaluate(daily, trades)
    spy_years, spy_summary = evaluate(spy, [])
    for field in ("trades", "closed_trades", "spread_usd", "commission_usd", "financing_usd"):
        del spy_summary[field]
    source_meta = {}
    for name, path in sources.items():
        with path.open("rb") as handle:
            source_meta[name] = dict(path=str(path), sha256=file_digest(handle, "sha256").hexdigest())
    summary = dict(start=str(args.start), end=str(args.end), starting_equity_usd=STARTING_EQUITY,
                   include_sundays=args.include_sundays, bars=coverage, inputs=source_meta,
                   gemini=gemini_summary | diagnostics, spy=spy_summary,
                   market_specs={name: asdict(market) for name, market in MARKETS.items()},
                   risk_fraction=RISK_FRACTION, signal_size_limit=SIZE_LIMIT,
                   entry_leverage_limit=LEVERAGE_LIMIT, daily_financing=FINANCING_PER_DAY,
                   roll_model="Weekday financing on remaining positions after stops, at session open bids.",
                   candle_close="UTC midnight" if args.daily_dir else "17:00 America/New_York",
                   limitations="Synthetic ask, full fills, stop gaps at open, no broker margin call or slippage.")
    args.output.mkdir(parents=True)
    record_csv(args.output / "yearly.csv", ("year", "gemini_net_pct", "spy_total_return_pct"),
               ((year, value, spy_years[year]) for year, value in gemini_years.items()))
    record_csv(args.output / "daily.csv", ("date", "gemini_equity_usd", "spy_equity_usd"),
               ((day, value, spy_value) for (day, value), (_, spy_value) in zip(daily, spy, strict=True)))
    record_csv(args.output / "trades.csv", tuple(Trade.__dataclass_fields__),
               (asdict(trade).values() for trade in trades))
    (args.output / "summary.json").write_text(json.dumps(summary, indent=2) + "\n")
    print(json.dumps(summary["gemini"], indent=2))
    print(json.dumps(summary["spy"], indent=2))


if __name__ == "__main__":
    main()
