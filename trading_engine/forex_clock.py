"""Offline replay of three scheduled forex trades on matched bid/ask M5 bars."""

import argparse
from collections import Counter, defaultdict, deque
from dataclasses import dataclass
from datetime import date, datetime, time, timedelta, timezone
import json
from math import floor, isfinite, log
from pathlib import Path
from statistics import mean
from zoneinfo import ZoneInfo

import duckdb
import numpy as np

from .alpaca_history import file_digest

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
    side: int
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
    Rule("yen_buy", "USDJPY", 1, "Asia/Tokyo", time(9, 30), time(9, 55), 1, 8.28, 140, .005),
    Rule("yen_short", "USDJPY", -1, "Asia/Tokyo", time(9, 55), time(10, 30), .5, 9.89, 140, .005),
    Rule("euro_short", "EURUSD", -1, "Europe/London", time(9), time(13), 1, 21.98, 500, .01),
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
        paths[side] = dict(file=path.name, sha256=file_digest(path))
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
    buy = rule.side == 1
    incoming, outgoing = (ask, bid) if buy else (bid, ask)
    entry = float(incoming["open"][first])
    previous = float((ask["close"][first-1] + bid["close"][first-1]) / 2)
    stop = previous * (1 - rule.side * rule.stop)
    price = float(outgoing["open"][last])
    target = outgoing["low"] if buy else outgoing["high"]
    hits = np.flatnonzero(rule.side * (target[first:last] - stop) <= 0)
    position = last
    reason = "clock"
    if len(hits):
        position = first + int(hits[0])
        at_open = float(outgoing["open"][position])
        price = min(at_open, stop) if buy else max(at_open, stop)
        reason = "stop_gap" if price != stop else "stop"
    return entry, price, stop, reason, int(outgoing["timestamp"][position])


def opportunities(sides):
    counters = {rule.tag: Counter() for rule in RULES}
    signals = []
    for rule in RULES:
        bars = sides[rule.pair]
        t = bars["bid"]["timestamp"]
        zone = ZoneInfo(rule.zone)
        first_date, last_date = (datetime.fromtimestamp(int(t[i]) / 1000, zone).date() for i in (0, -1))
        incoming, outgoing = (bars["ask"], bars["bid"]) if rule.side == 1 else (bars["bid"], bars["ask"])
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
            paper = rule.side * log(float(outgoing["open"][k] / incoming["open"][i])) * 1e4
            signals.append(dict(day=day.isoformat(), tag=rule.tag, pair=rule.pair, direction=rule.side,
                                entry_ms=opened, exit_bar_ms=exit_time, exit=exit_, entry=entry, stop=stop,
                                reason=reason, paper_move_bps=paper, spread_price=actual_spread))
    return sorted(signals, key=lambda s: (s["entry_ms"], s["tag"])), counters


def paper_return_bps(signal, pair, commission=COMMISSION):
    dollars_per_unit = 1 if pair == "USDJPY" else signal["entry"]
    return signal["paper_move_bps"] - commission / dollars_per_unit * 1e4


def simulate(signals, *, commission=COMMISSION, capped=True, gated=True, start_after=None,
             enabled=None, deposits=(), execution=None, max_order_units=None):
    rules = {rule.tag: rule for rule in RULES}
    scale = 1 / max(rule.multiple for rule in RULES) if capped else 1
    books = {rule.tag: deque(maxlen=rule.window) for rule in RULES}
    pending = deque(deposits)
    equity = 0.0 if pending else START_CAPITAL
    records = []

    def fund_through(day):
        nonlocal equity
        while pending and pending[0][0] <= day:
            funding_day, amount = pending.popleft()
            equity += amount
            records.append(dict(day=funding_day, event="deposit", amount=amount, equity=equity, taken=False))

    for signal in signals:
        rule = rules[signal["tag"]]
        if enabled is not None and rule.tag not in enabled:
            continue
        book_ = books[rule.tag]
        entry = signal["entry"]
        sizing_price = 1 if rule.pair == "USDJPY" else entry
        allowed = not gated or len(book_) < rule.window or sum(book_) > 0
        shadow = paper_return_bps(signal, rule.pair, commission)
        book_.append(shadow)
        if start_after is not None and signal["day"] <= start_after:
            continue
        fund_through(signal["day"])
        if not allowed or equity <= 0:
            records.append(dict(signal, taken=False))
            continue
        units = floor(equity * rule.multiple * scale / sizing_price)
        if max_order_units is not None and units > max_order_units:
            signal = dict(signal, requested_units=units)
            units = max_order_units
        if not units:
            records.append(dict(signal, taken=False))
            continue
        if execution is not None:
            signal = {**signal, **execution(signal, equity, units, commission)}
            if signal.get("entry_rejected"):
                records.append(dict(signal, taken=False))
                continue
        exit_ = signal["exit"]
        gross = rule.side * units * (exit_ - entry) / (exit_ if rule.pair == "USDJPY" else 1)
        charged = units * commission
        net = gross - charged
        before = equity
        equity += net
        records.append(dict(signal, taken=True, units=units, notional=units*sizing_price, before=before,
                            equity=equity, gross=gross, commission=charged, net=net))
    if pending:
        fund_through(pending[-1][0])
    return records


def summarize(rows, start):
    trades = [row for row in rows if row["taken"]]
    wins = [row["net"] for row in trades if row["net"] > 0]
    losses = [row["net"] for row in trades if row["net"] < 0]
    high, equity, drawdown = start, start, 0
    for row in trades:
        equity += row["net"]
        high = max(equity, high)
        drawdown = max(drawdown, (high - equity) / high)
    return dict(start=start, end=equity, net=equity-start, return_pct=(equity/start-1)*100 if start else None,
                max_drawdown_pct=100*drawdown, eligible=len(rows), taken=len(trades), wins=len(wins),
                losses=len(losses), stops=sum(row["reason"].startswith("stop") for row in trades),
                average_win=mean(wins) if wins else None, average_loss=mean(losses) if losses else None,
                profit_factor=sum(wins)/-sum(losses) if losses else None,
                commission=sum(row["commission"] for row in trades),
                gross_after_spread=sum(row["gross"] for row in trades))


def rule_results(rows):
    result = {}
    for rule in RULES:
        selected = [row for row in rows if row.get("tag") == rule.tag]
        taken = [row for row in selected if row["taken"]]
        result[rule.tag] = dict(eligible=len(selected), taken=len(taken), net=sum(row["net"] for row in taken))
    return result


def funded_summary(rows, start=0.0):
    deposits = [row for row in rows if row.get("event") == "deposit"]
    trades = [row for row in rows if row["taken"]]
    contributions = sum(row["amount"] for row in deposits)
    base = summarize([row for row in rows if row.get("event") != "deposit"], start + contributions)
    base.pop("return_pct")
    # Chain trade returns across deposits while the account is flat between trades.
    index = peak = 1.0
    drawdown = 0.0
    for trade in trades:
        index *= trade["equity"] / trade["before"]
        peak = max(peak, index)
        drawdown = max(drawdown, 1 - index / peak)
    return dict(base, start=start,
                time_weighted_return_pct=(index-1)*100, max_drawdown_pct=100*drawdown,
                contributions=contributions, deposit_count=len(deposits))


def monthly_comparison(signals, checks, output, amount, *, capped=True):
    first = date(TRAIN_END.year + 1, 1, 1)
    last = min(datetime.fromisoformat(audit["last_utc"]).date() for audit in checks.values())
    deposits = [(date(year, month, 1).isoformat(), amount) for year in range(first.year, last.year + 1)
                for month in range(1, 13) if first <= date(year, month, 1) <= last]
    if not deposits:
        raise ValueError("No shared forex candles in the contribution period")
    signals = [signal for signal in signals if signal["day"] <= last.isoformat()]
    strategies = {"all_three": None, "short_only": {rule.tag for rule in RULES if rule.side == -1}}
    comparisons = {}
    for name, enabled in strategies.items():
        rows = simulate(signals, capped=capped, enabled=enabled,
                        start_after=TRAIN_END.isoformat(), deposits=deposits)
        comparisons[name] = dict(funded_summary(rows), by_rule=rule_results(rows), by_year={})
        year_start = 0.0
        for year in range(first.year, last.year + 1):
            yearly = funded_summary([row for row in rows if row["day"].startswith(str(year))], year_start)
            comparisons[name]["by_year"][str(year)] = yearly
            year_start = yearly["end"]
        with (output / f"{name}-monthly.jsonl").open("x") as stream:
            for row in rows:
                stream.write(json.dumps(row) + "\n")
    return dict(monthly_contribution=amount, sizing="1x" if capped else "original",
                first_deposit=deposits[0][0],
                last_deposit=deposits[-1][0], end_date=last.isoformat(), strategies=comparisons)


def run(root, output, monthly_contribution=None, *, original_sizing=False):
    sides, checks = {}, {}
    with duckdb.connect(config={"threads": 2}) as con:
        for pair in ("USDJPY", "EURUSD"):
            sides[pair], checks[pair] = load(con, root, pair)
    signals, skips = opportunities(sides)
    if not signals or any(a["exit_bar_ms"] > b["entry_ms"] for a,b in zip(signals, signals[1:])):
        raise ValueError("Expected nonoverlapping clock strategy opportunities")
    if monthly_contribution is not None:
        output.mkdir(parents=True)
        report = monthly_comparison(signals, checks, output, monthly_contribution, capped=not original_sizing)
        report.update(data=checks, skipped=skips, training_through=TRAIN_END.isoformat(),
                      commission_usd_per_100k_round_trip=3.5)
        (output / "results.json").write_text(json.dumps(report, indent=2) + "\n")
        return
    modes = {
        "capped_gated": {},
        "capped_ungated": dict(gated=False),
        "capped_double_commission": dict(commission=COMMISSION*2),
        "original_sizing_gated": dict(capped=False),
    }
    output.mkdir(parents=True)
    cutoff = TRAIN_END.isoformat()
    report = dict(data=checks, skipped=skips, initial_usd=START_CAPITAL, training_through=cutoff,
                  source_sizing_multiples={rule.tag: rule.multiple for rule in RULES},
                  commission_usd_per_100k_round_trip=3.5, modes={})
    for name, options in modes.items():
        records = simulate(signals, **options)
        phases = defaultdict(list)
        for row in records:
            phases["source_training" if row["day"] <= cutoff else "later_years"].append(row)
        training = summarize(phases["source_training"], START_CAPITAL)
        later = summarize(phases["later_years"], training["end"])
        yearly = {}
        year_start = START_CAPITAL
        for year in sorted({row["day"][:4] for row in records}):
            yearly[year] = summarize([row for row in records if row["day"].startswith(year)], year_start)
            year_start = yearly[year]["end"]
        rebased = simulate(signals, start_after=cutoff, **options)
        report["modes"][name] = dict(source_training=training, later_years=later,
                                    later_years_from_3000=summarize(rebased, START_CAPITAL),
                                    later_year_rules_from_3000=rule_results(rebased),
                                    full=summarize(records, START_CAPITAL), years=yearly,
                                    trade_rules={phase: rule_results(rows) for phase, rows in phases.items()})
        with (output / f"{name}-trades.jsonl").open("x") as stream:
            for row in records:
                stream.write(json.dumps(row) + "\n")
        print(name, "later years net", round(later["net"],2), "trades", later["taken"],
              "max drawdown %", round(later["max_drawdown_pct"],2), flush=True)
    (output / "results.json").write_text(json.dumps(report, indent=2) + "\n")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--data", type=Path, default=DATA_ROOT)
    parser.add_argument("--monthly-contribution", type=float,
                        help="Compare all three rules with the two shorts, funded monthly from January 2021")
    parser.add_argument("--original-sizing", action="store_true",
                        help="Use the original leveraged sizing in the monthly comparison")
    parser.add_argument("--output", type=Path, required=True)
    args = parser.parse_args()
    if args.monthly_contribution is not None and (
            not isfinite(args.monthly_contribution) or args.monthly_contribution <= 0):
        parser.error("--monthly-contribution must be finite and positive")
    if args.original_sizing and args.monthly_contribution is None:
        parser.error("--original-sizing requires --monthly-contribution")
    run(args.data, args.output, args.monthly_contribution, original_sizing=args.original_sizing)


if __name__ == "__main__":
    main()
