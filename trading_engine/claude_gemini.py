"""Backtest Claude's forex shorts and Gemini's daily strategy on one account."""

import argparse
import json
from collections import Counter, defaultdict, deque
from dataclasses import asdict
from datetime import date, datetime
from math import floor, isfinite, prod
from pathlib import Path

import duckdb

from .forex_clock import (
    BAR_MS, COMMISSION, DATA_ROOT, RULES, START_CAPITAL, TRAIN_END, load, opportunities,
    paper_return_bps, settlement_day,
)
from .forex_margin import OANDA_US_RATES, margin_fill
from .gemini_ibs import DAY, MARKETS, evaluate, jpy_closes, NY_CANDLES, load_ny_bars, session_open, read_rows, record_csv, replay


SHORTS = {rule.tag: rule for rule in RULES}


def claude_schedule(signals, first, last):
    """Precompute rolling gates using only prior days for the reservation decision."""
    by_day = defaultdict(list)
    for signal in signals:
        if signal["tag"] in SHORTS:
            by_day[date.fromisoformat(signal["day"])].append(signal)
    histories = {tag: deque(maxlen=rule.window) for tag, rule in SHORTS.items()}
    reserved, eligible = set(), {}
    day = min(first, min(by_day, default=first))
    while day <= last:
        enabled = {
            tag for tag, history in histories.items()
            if len(history) < SHORTS[tag].window or sum(history) > 0
        }
        if day.weekday() < 5 and ("euro_short" in enabled or
                                  ("yen_short" in enabled and settlement_day(day))):
            reserved.add(day)
        # Each tag has just one opportunity per day. Its hypothetical exit
        # updates its own gate for the following day, even if a trade is skipped.
        eligible[day] = [signal for signal in by_day[day] if signal["tag"] in enabled]
        for signal in by_day[day]:
            histories[signal["tag"]].append(paper_return_bps(signal, signal["pair"]))
        day += DAY
    return reserved, eligible


class ClaudeReplay:
    def __init__(self, tapes, eligible):
        self.tapes = tapes
        self.eligible = eligible
        self.trades = []
        self.rejections = Counter()
        self.busy_days = set()

    def run_day(self, day, equity, occupied):
        signals = self.eligible[day]
        if occupied:
            if signals:
                self.busy_days.add(day)
            self.rejections["gemini_has_position"] += len(signals)
            return 0.0
        pnl = 0.0
        available_at = 0
        for signal in signals:
            if signal["entry_ms"] < available_at:
                self.rejections["claude_has_position"] += 1
                continue
            cash = equity + pnl
            rule = SHORTS[signal["tag"]]
            dollars_per_unit = 1.0 if rule.pair == "USDJPY" else signal["entry"]
            units = min(10_000_000, floor(cash * rule.multiple / dollars_per_unit))
            if units <= 0:
                self.rejections["no_equity"] += 1
                continue
            fill = margin_fill(self.tapes[rule.pair], signal, cash, units, COMMISSION, OANDA_US_RATES[rule.pair])
            if fill.get("entry_rejected"):
                self.rejections["insufficient_margin"] += 1
                continue
            price = fill.get("exit", signal["exit"])
            reason = fill.get("reason", signal["reason"])
            exit_ms = fill.get("exit_bar_ms", signal["exit_bar_ms"])
            if reason in {"stop", "liquidation_intrabar"}:
                # Only the end of that M5 bar confirms an intrabar exit.
                exit_ms += BAR_MS
            if exit_ms < signal["entry_ms"]:
                raise AssertionError("FX close precedes its entry")
            available_at = exit_ms
            gross = units * (signal["entry"] - price) / (price if rule.pair == "USDJPY" else 1)
            net = gross - units * COMMISSION
            pnl += net
            self.trades.append(dict(
                day=day.isoformat(), market=rule.pair, tag=rule.tag, entry_ms=signal["entry_ms"],
                exit_confirmed_ms=exit_ms, entry=signal["entry"], exit=price, exit_reason=reason,
                units=units, entry_notional_usd=units * dollars_per_unit, commission_usd=units * COMMISSION,
                net_usd=net, equity_after_usd=cash + net,
            ))
        return pnl


def daily_return_factors(daily, deposits):
    """Remove start-of-day external cash flows before compounding daily returns."""
    previous = START_CAPITAL
    factors = []
    for day, closing in daily:
        prior_with_flow = previous + deposits.get(day, 0.0)
        factors.append((day, closing / prior_with_flow if prior_with_flow > 0 else 1.0))
        previous = closing
    return factors


def funded_performance(daily, deposits):
    index = START_CAPITAL
    flow_adjusted = []
    for day, factor in daily_return_factors(daily, deposits):
        index *= factor
        flow_adjusted.append((day, index))
    annual, stats = evaluate(flow_adjusted, [], starting_equity=START_CAPITAL)
    contributed = START_CAPITAL + sum(deposits.values())
    closing = daily[-1][1]
    return annual, dict(ending_usd=closing, total_contributed_usd=contributed,
                        net_profit_usd=closing - contributed, return_pct=stats["return_pct"],
                        daily_drawdown_pct=stats["daily_drawdown_pct"])


def priority_schedule(claude_factors, gemini_factors, lookback, reserved, start):
    """Score completed session dates before allowing entries on the decision day."""
    claude_history = deque(maxlen=lookback)
    gemini_history = deque(maxlen=lookback)
    rows, claude_priority_days = [], set()
    previous = None
    for (day, claude_factor), (gemini_day, gemini_factor) in zip(claude_factors, gemini_factors, strict=True):
        if day != gemini_day or (previous is not None and day != previous + DAY):
            raise ValueError("Shadow return histories must cover the same consecutive calendar days")
        if day >= start:
            ready = len(claude_history) == lookback
            claude_score = prod(claude_history) - 1.0 if ready else None
            gemini_score = prod(gemini_history) - 1.0 if ready else None
            claude_leads = ready and claude_score > gemini_score
            reserve = claude_leads and day in reserved
            if reserve:
                claude_priority_days.add(day)
            priority = "claude" if claude_leads else "first_available"
            rows.append((day, claude_score, gemini_score, priority, reserve))
        claude_history.append(claude_factor)
        gemini_history.append(gemini_factor)
        previous = day
    return claude_priority_days, rows


def benchmark_curve(days, nav, deposits):
    previous = nav[max(day for day in nav if day < days[0])][0]
    invested, cash = START_CAPITAL, 0.0
    daily = []
    for day in days:
        cash += deposits.get(day, 0.0)
        if day in nav:
            value, distribution = nav[day]
            invested = invested * (value + distribution) / previous + cash
            cash = 0.0
            previous = value
        daily.append((day, invested + cash))
    return daily


def run_test(start, end, bars, jpy, nav, tapes, reserved, eligible, output, *, monthly_deposit=0.0,
             priority_windows=(), prior_shadow=None):
    if end not in nav:
        raise ValueError(f"Missing SPY closing NAV on {end}")
    summary, yearly, curves = {}, {}, {}
    days = [start + i * DAY for i in range((end - start).days + 1)]
    deposits = {day: monthly_deposit for day in days if day.day == 1} if monthly_deposit else {}
    shadow_factors = {}
    adaptive = {f"hybrid_recent_{window}d": window for window in priority_windows}
    output.mkdir(parents=True)
    for name in ("claude_only", "gemini_original", "gemini_one_position",
                 "hybrid_first_available", "hybrid_reserve_claude", *adaptive):
        fx = ClaudeReplay(tapes, eligible)
        gemini, diagnostics = [], {}
        if name == "claude_only":
            daily = []
            cash = START_CAPITAL
            for day in days:
                cash += deposits.get(day, 0.0)
                cash += fx.run_day(day, cash, False)
                daily.append((day, cash))
        else:
            hybrid = name.startswith("hybrid")
            reservation_days = reserved if name == "hybrid_reserve_claude" else set()
            if name in adaptive:
                window = adaptive[name]
                history = [
                    (prior_shadow[shadow][-window:] if prior_shadow else []) + shadow_factors[shadow]
                    for shadow in ("claude_only", "gemini_one_position")
                ]
                reservation_days, priority_rows = priority_schedule(*history, window, reserved, start)
                record_csv(output / f"{name}-priority.csv",
                           ("date", "claude_trailing_return", "gemini_trailing_return",
                            "priority", "reserved_for_claude"), priority_rows)
            daily, gemini, diagnostics = replay(
                bars, jpy, start, end, starting_equity=START_CAPITAL,
                single_position=name != "gemini_original",
                reserve_day=reservation_days.__contains__ if reservation_days else None,
                intraday_replay=fx.run_day if hybrid else None,
                deposits=deposits,
            )
            if hybrid:
                verify_no_overlap(gemini, fx.trades, end)
        yearly[name], stats = funded_performance(daily, deposits)
        if name in ("claude_only", "gemini_one_position"):
            shadow_factors[name] = daily_return_factors(daily, deposits)
        curves[name] = [value for _, value in daily]
        summary[name] = dict(stats,
            claude_trades=len(fx.trades), gemini_trades=len(gemini),
            claude_rejections=dict(fx.rejections), claude_days_blocked_by_gemini=len(fx.busy_days),
            gemini_diagnostics=diagnostics,
        )
        for strategy, trades in (("gemini", [asdict(t) for t in gemini]), ("claude", fx.trades)):
            if trades:
                record_csv(output / f"{name}-{strategy}.csv", tuple(trades[0]),
                           (row.values() for row in trades))

    spy_daily = benchmark_curve(days, nav, deposits)
    yearly["spy"], summary["spy"] = funded_performance(spy_daily, deposits)
    curves["spy"] = [value for _, value in spy_daily]
    record_csv(output / "daily.csv", ("date", "deposit_usd", *curves),
               zip(days, (deposits.get(day, 0.0) for day in days), *curves.values(), strict=True))
    record_csv(output / "yearly.csv", ("year", *yearly),
               ((year, *(series[year] for series in yearly.values())) for year in yearly["spy"]))
    year_end_indices = {day.year: i for i, day in enumerate(days)}
    annual_flows = Counter()
    for day, amount in deposits.items():
        annual_flows[day.year] += amount
    annual_details = []
    for name, curve in curves.items():
        opening = START_CAPITAL
        for year, i in year_end_indices.items():
            close = curve[i]
            amount = annual_flows[year]
            annual_details.append((year, name, opening, amount, close, close - opening - amount,
                                   yearly[name][year]))
            opening = close
    record_csv(output / "annual-detail.csv",
               ("year", "strategy", "opening_usd", "deposits_usd", "closing_usd", "net_profit_usd",
                "time_weighted_return_pct"), annual_details)
    (output / "summary.json").write_text(json.dumps(summary, indent=2) + "\n")
    print(f"{start} to {end}")
    for name, info in summary.items():
        print(f"{name:27s} ${info['ending_usd']:>10,.2f}  {info['return_pct']:+8.2f}%"
              f"  drawdown {info['daily_drawdown_pct']:5.2f}%")


    return shadow_factors


def verify_no_overlap(gemini, claude, last):
    def opening_ms(day):
        return int(session_open(day).timestamp() * 1000)

    intervals = [(row["entry_ms"], row["exit_confirmed_ms"]) for row in claude]
    for trade in gemini:
        end = trade.exit_day or (last + DAY)
        if trade.exit_reason in {"intraday_stop", "account_depleted"}:
            end += DAY
        intervals.append((opening_ms(trade.entry_day), opening_ms(end)))
    intervals.sort()
    for (_, exit_), (entry, _) in zip(intervals, intervals[1:]):
        if exit_ > entry:
            raise AssertionError("Concurrent positions in the shared account")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--data", type=Path, default=DATA_ROOT)
    parser.add_argument("--spy-nav", type=Path, required=True)
    parser.add_argument("--end", type=date.fromisoformat, required=True)
    parser.add_argument("--output", type=Path, required=True)
    parser.add_argument("--ny-candles", type=Path, default=NY_CANDLES)
    parser.add_argument("--monthly-deposit", type=float, default=0.0,
                        help="Deposit this amount on the first of each month from 2021 onward")
    parser.add_argument("--priority-window-days", type=int, action="append", default=[],
                        help="Add a hybrid priority variant using this many completed calendar days")
    args = parser.parse_args()
    if not isfinite(args.monthly_deposit) or args.monthly_deposit < 0:
        parser.error("--monthly-deposit must be finite and nonnegative")
    if any(window <= 0 for window in args.priority_window_days):
        parser.error("--priority-window-days must be positive")
    windows = sorted(set(args.priority_window_days))
    tapes, audits = {}, {}
    with duckdb.connect(config={"threads": 2}) as con:
        for pair in OANDA_US_RATES:
            tapes[pair], audits[pair] = load(con, args.data, pair)
    common_end = min(datetime.fromisoformat(row["last_utc"]).date() for row in audits.values())
    if args.end > common_end or args.end <= TRAIN_END:
        parser.error("End must be after training and on or before the last shared FX date")
    signals, gaps = opportunities(tapes)
    first = max(datetime.fromisoformat(row["first_utc"]).date() for row in audits.values())
    reserved, eligible = claude_schedule(signals, first, args.end)
    bars = load_ny_bars(args.ny_candles)
    for name in MARKETS:
        if max(bars[name]) < args.end:
            raise ValueError(f"{name} does not cover {args.end}")
    jpy = jpy_closes(args.data / audits["USDJPY"]["files"]["bid"]["file"])
    nav = {date.fromisoformat(row["date"]): (float(row["nav"]), float(row["distribution"]))
           for row in read_rows(args.spy_nav)}
    args.output.mkdir(parents=True)
    assumption = dict(gemini_close="17:00 America/New_York", gemini_source=str(args.ny_candles),
                      starting_equity_usd=START_CAPITAL,
                      monthly_deposit_from_2021_usd=args.monthly_deposit,
                      deposit_timing="First calendar day before orders. SPY deposits buy at the next published NAV.",
                      return_method="Daily time-weighted with deposits excluded.",
                      forex_inputs=audits,
                      forex_coverage={tag: gaps[tag] for tag in SHORTS},
                      priority_first_available="Gemini has the first entry opportunity at each eligible New York session open.",
                      priority_reserve_claude="Skip Gemini entries on a day with an enabled scheduled FX window.",
                      priority_windows_calendar_days=windows,
                      adaptive_priority=("Compare prior completed session dates of standalone Claude and single-position "
                                         "Gemini time-weighted returns. Reserve Claude's scheduled window if it leads. "
                                         "Use first available for ties and before warmup. Seed 2021 with pre-2021 returns."),
                      no_overlap="One open position total. D1 stops release the budget at the end of the New York bar.",
                      gemini_tie_order=list(MARKETS), claude_order_unit_cap=10_000_000,
                      claude_margin_rates=OANDA_US_RATES, original_sizing=True)
    (args.output / "assumptions.json").write_text(json.dumps(assumption, indent=2) + "\n")
    prior = run_test(first, TRAIN_END, bars, jpy, nav, tapes, reserved, eligible, args.output / "development",
                     priority_windows=windows)
    run_test(TRAIN_END + DAY, args.end, bars, jpy, nav, tapes, reserved, eligible, args.output / "evaluation",
             monthly_deposit=args.monthly_deposit, priority_windows=windows, prior_shadow=prior)


if __name__ == "__main__":
    main()
