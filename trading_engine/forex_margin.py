"""Compare scheduled forex trades under U.S. retail margin scenarios."""

import argparse
from datetime import date, datetime, timedelta
import json
from pathlib import Path

import duckdb

from .forex_clock import (
    COMMISSION, DATA_ROOT, RULES, TRAIN_END, funded_summary, load, opportunities, rule_results, simulate,
)


OANDA_US_RATES = {"USDJPY": .05, "EURUSD": .02}
SOURCES = (
    "https://www.oanda.com/us-en/trading/calculating-margin/",
    "https://help.oanda.com/us/en/faqs/margin-examples.htm",
)


def margin_fill(bars, signal, equity, units, commission, rate):
    """Check collateral using sided quotes and liquidate on the closing side."""
    usd_base = signal["pair"] == "USDJPY"
    direction = signal["direction"]
    entry = signal["entry"]
    balance = equity - units * commission
    closing, conversion = (bars["bid"], bars["ask"]) if direction == 1 else (bars["ask"], bars["bid"])
    times = closing["timestamp"]
    start = int(times.searchsorted(signal["entry_ms"]))
    end = int(times.searchsorted(signal["exit_bar_ms"]))

    def conditions(close_px, base_px):
        # USD/JPY already has USD notional. EUR/USD margin converts its base
        # currency at the ask for longs or bid for shorts.
        margin = units * rate * (1 if usd_base else base_px)
        nav = balance + units * direction * (close_px - entry) / (close_px if usd_base else 1)
        return nav, margin

    nav, margin = conditions(float(closing["open"][start]), entry)
    result = dict(margin_rate=rate, entry_margin_usd=margin, entry_margin_fraction=margin / equity,
                  entry_available_margin_usd=nav-margin, margin_call=False, peak_closeout_pct=0.0)
    if nav <= 0 or nav < margin:
        return dict(result, entry_rejected=True, reason="insufficient_margin")

    def monitor(close_px, base_px):
        nav, margin = conditions(close_px, base_px)
        pct = 50 * margin / nav if nav > 0 else 100.0
        result["peak_closeout_pct"] = max(result["peak_closeout_pct"], pct)
        result["margin_call"] |= nav <= margin
        return nav <= .5 * margin

    for i in range(start, end+1):
        close_open, base_open = float(closing["open"][i]), float(conversion["open"][i])
        if monitor(close_open, base_open):
            return dict(result, reason="liquidation_at_open", exit=close_open, exit_bar_ms=int(times[i]))
        if i == end and signal["reason"] == "clock":
            break
        # Cap the adverse path at the stop unless the position gapped through it
        # at the open. A conversion bar high bounds intrabar margin use.
        if i == end and signal["reason"] == "stop_gap":
            break
        extreme = float(closing["low" if direction == 1 else "high"][i])
        adverse = direction * max(direction * extreme, direction * signal["stop"])
        base_high = float(conversion["high"][i])
        base_bound = min(base_high, adverse) if direction == -1 else base_high
        if monitor(adverse, base_bound):
            return dict(result, reason="liquidation_intrabar", exit=extreme,
                        exit_bar_ms=int(times[i]))
    return result


def margin_summary(rows, start=0.0):
    result = funded_summary(rows, start)
    trades = [row for row in rows if row["taken"]]
    result.update(
        entry_rejections=sum(row.get("entry_rejected", False) for row in rows),
        orders_capped=sum("requested_units" in row for row in trades),
        margin_calls=sum(row.get("margin_call", False) for row in trades),
        liquidations=sum(row["reason"].startswith("liquidation") for row in trades),
        peak_initial_margin_pct=100 * max((row.get("entry_margin_fraction", 0) for row in trades), default=0),
        peak_closeout_pct=max((row.get("peak_closeout_pct", 0) for row in trades), default=0),
        max_trade_notional=max((row["notional"] for row in trades), default=0),
    )
    return result


def run(root, output, *, include_yen_buy=False, full_history=False, max_order_units=None):
    tapes, checks = {}, {}
    with duckdb.connect(config={"threads": 2}) as con:
        for pair in OANDA_US_RATES:
            tapes[pair], checks[pair] = load(con, root, pair)
    signals, skipped = opportunities(tapes)
    enabled = {rule.tag for rule in RULES if include_yen_buy or rule.side == -1}
    first_shared = max(datetime.fromisoformat(audit["first_utc"]).date() for audit in checks.values())
    last = min(datetime.fromisoformat(audit["last_utc"]).date() for audit in checks.values())
    first = first_shared if full_history else max(first_shared, TRAIN_END + timedelta(days=1))
    if last < first:
        raise ValueError("No shared data in the requested test period")
    start_year = first.year
    signals = [signal for signal in signals if signal["tag"] in enabled and signal["day"] <= last.isoformat()]
    if any(previous["exit_bar_ms"] > current["entry_ms"] for previous, current in zip(signals, signals[1:])):
        raise ValueError("Margin model requires nonoverlapping trades")
    deposits = [(date(year, month, 1).isoformat(), 1500.0)
                for year in range(start_year, last.year+1) for month in range(1, 13)
                if first.replace(day=1) <= date(year, month, 1) <= last]
    output.mkdir(parents=True)
    report = dict(
        data=checks, rules=sorted(enabled), skipped={k: value for k, value in skipped.items() if k in enabled},
        start_date=first.isoformat(), end_date=last.isoformat(), sizing="original",
        strategy_development_through=TRAIN_END.isoformat(),
        commission_usd_per_100k_round_trip=COMMISSION*100_000, monthly_deposit_usd=1500,
        margin_call_nav_to_margin=1, liquidation_nav_to_margin=.5, sources=SOURCES, scenarios={},
        max_order_units=max_order_units,
    )
    for name, rates in (("prior_replay", None), ("us_broker", OANDA_US_RATES),
                        ("double_margin", {pair: 2*rate for pair, rate in OANDA_US_RATES.items()})):
        def execute(signal, equity, units, commission):
            return margin_fill(tapes[signal["pair"]], signal, equity, units, commission, rates[signal["pair"]])

        rows = simulate(signals, capped=False, start_after=(first - timedelta(days=1)).isoformat(), deposits=deposits,
                        execution=execute if rates else None, max_order_units=max_order_units)
        result = dict(margin_rates=rates, **margin_summary(rows), by_rule=rule_results(rows), by_year={})
        opening = 0.0
        for year in range(start_year, last.year+1):
            annual = margin_summary([row for row in rows if row["day"].startswith(str(year))], opening)
            result["by_year"][str(year)] = annual
            opening = annual["end"]
        report["scenarios"][name] = result
        with (output / f"{name}-ledger.jsonl").open("x") as stream:
            for row in rows:
                stream.write(json.dumps(row) + "\n")
        print(name, f"net {result['net']:+.2f}", f"entries rejected {result['entry_rejections']}",
              f"liquidations {result['liquidations']}", flush=True)
    (output / "results.json").write_text(json.dumps(report, indent=2) + "\n")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--data", type=Path, default=DATA_ROOT)
    parser.add_argument("--include-yen-buy", action="store_true",
                        help="Also trade the 09:30–09:55 Tokyo USD/JPY long on its scheduled days")
    parser.add_argument("--full-history", action="store_true",
                        help="Start trades and deposits in the first month of the shared data")
    parser.add_argument("--max-order-units", type=int,
                        help="Cap each market order at this many base-currency units")
    parser.add_argument("--output", type=Path, required=True)
    args = parser.parse_args()
    if args.max_order_units is not None and args.max_order_units <= 0:
        parser.error("--max-order-units must be positive")
    run(args.data, args.output, include_yen_buy=args.include_yen_buy, full_history=args.full_history,
        max_order_units=args.max_order_units)


if __name__ == "__main__":
    main()
