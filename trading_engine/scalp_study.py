"""Run chronological research for the bidirectional scalping rules."""
import argparse
from collections import Counter, defaultdict
import csv
import json
from pathlib import Path
from statistics import mean, median

from .alpaca_history import file_digest
from .scalp_data import ROOT, save
from .scalp_features import load_day
from .scalp_replay import Replay
from .scalp_signals import CASES, RULES, signals

LIQUID_TEN = frozenset("AAPL AMD AMAT AVGO CSCO INTC MSFT MU NVDA QCOM QQQ".split())


def metrics(trades):
    wins = [x["net"] for x in trades if x["net"] > 0]
    losses = [x["net"] for x in trades if x["net"] < 0]
    holds = [x["hold"] for x in trades]
    result = {k: sum(x[k] for x in trades)
              for k in ("gross", "net", "fees", "borrow", "slippage", "spread", "turnover")}
    return dict(result, round_trips=len(trades), wins=len(wins), losses=len(losses),
                win_rate=len(wins) / len(trades) if trades else None,
                average_win=mean(wins) if wins else None, average_loss=mean(losses) if losses else None,
                expectancy=mean([x["net"] for x in trades]) if trades else None,
                profit_factor=sum(wins) / -sum(losses) if losses else None,
                average_hold=mean(holds) if holds else None, median_hold=median(holds) if holds else None)


def summary(result, date):
    trades = result["trades"]
    groups = {
        "by_symbol": lambda x: x["symbol"], "by_strategy": lambda x: x["strategy"],
        "by_side": lambda x: "long" if x["side"] == 1 else "short",
        "by_regime": lambda x: x["regime"], "by_hour_from_open": lambda x: str(x["entry"] // 3_600_000_000_000),
    }
    entry_orders = [o for o in result["orders"] if o["event"] == "entry"]
    statuses = Counter(o["status"] for o in entry_orders)
    filled = statuses["filled"] + statuses["partial_cancel"]
    row = {k: v for k, v in result.items() if k not in ("orders", "trades", "equity")}
    row.update(metrics(trades), date=date, return_pct=100 * (result["end"] / result["start"] - 1),
               orders_submitted=len(result["orders"]), entry_submitted=len(entry_orders),
               entry_filled=filled, entry_cancelled=statuses["cancelled"] + statuses["partial_cancel"],
               statuses=statuses, fill_rate=filled / len(entry_orders) if entry_orders else None)
    for name, group in groups.items():
        rows = defaultdict(list)
        for trade in trades:
            rows[group(trade)].append(trade)
        row[name] = {key: metrics(value) for key, value in sorted(rows.items())}
    return row


def validate_config(cfg):
    if (cfg["capital"] != 3000 or not 100 <= cfg["size"] <= 300 or not 1 <= cfg["max_positions"] <= 10 or
            not 0 < cfg["gross"] <= cfg["capital"] or not 0 < cfg["net"] <= cfg["gross"] or
            not 0 < cfg["symbol_limit"] <= 300 or cfg["short_mode"] not in ("disabled", "hypothetical_etb") or
            cfg["direction"] not in (-1, 0, 1) or not set(cfg["strategies"]) <= RULES.keys() or
            not 3 <= cfg["target_bps"] <= 20 or not 0 < cfg["stop_bps"] <= 40 or
            not 5 <= cfg["hold"] <= 300 or not 1 <= cfg["timeout"] <= 30 or
            cfg["step"] < 1 or cfg["borrow_apr"] < 0 or
            not cfg["offsets"] or any(n < 0 or not isinstance(n, int) for n in cfg["offsets"])):
        raise ValueError("Invalid scalping config or exposure limits")


def variants(config):
    result = {}
    for rule, (_, sides) in RULES.items():
        if rule in config["strategies"]:
            for side in (0, *sides) if len(sides) > 1 else sides:
                name = {0: "both", 1: "long", -1: "short"}[side]
                result[f"{rule}-{name}"] = (dict(config, strategies=[rule], direction=side), "baseline", False)
    result.update({
        "combined": (config, "baseline", False),
        "unfiltered": (dict(config, regime_filter=False), "baseline", False),
        "long-only": (dict(config, short_mode="disabled", direction=1), "baseline", False),
        "short-only": (dict(config, direction=-1), "baseline", False),
        "ten-stocks": (config, "baseline", True),
        "cash-no-reuse": (dict(config, short_mode="disabled", direction=1, reuse=False), "baseline", False),
    })
    return result


def rank(rows):
    return sorted(rows, key=lambda name: (
        sum(day["realized"] for day in rows[name]), min(day["realized"] for day in rows[name]),
        -max(day["drawdown"] for day in rows[name]), name,
    ), reverse=True)


def run(args):
    path = args.data / "scalp-manifest.json"
    manifest = json.loads(path.read_text())
    config = json.loads(args.config.read_text())
    search = [dict(config, **params) for params in config.pop("search")]
    for cfg in [config, *search]:
        validate_config(cfg)
    sessions = manifest["sessions"]
    dates = [s["date"] for s in sessions]
    if len(dates) != 5 or sorted(set(dates)) != dates or not manifest["complete"] or manifest["missing"]:
        raise ValueError("Requires five complete chronological sessions")
    if manifest.get("feed") != "sip" or len(manifest["symbols"]) != 31 or "QQQ" not in manifest["symbols"]:
        raise ValueError("Expected the 30 equities and full-session QQQ SIP data")
    if any(old["settles"] > new["date"] for old, new in zip(sessions, sessions[1:])):
        raise ValueError("A later session starts before the prior session's settlement")
    args.output.mkdir(parents=True, exist_ok=False)
    ledgers = args.output / "ledgers"
    ledgers.mkdir()
    report = {
        "dates": dates, "manifest_sha256": file_digest(path), "config_sha256": file_digest(args.config),
        "implementation": {name: file_digest(Path(__file__).with_name(name))
                           for name in ("scalp_study.py", "scalp_signals.py", "scalp_features.py", "scalp_replay.py",
                                        "scalp_data.py", "research.py", "backtest.py")},
        "development": {}, "validation": {}, "holdout": {},
        "search_settings": search, "scenarios": {name: vars(case) for name, case in CASES.items()},
    }
    fixed = variants(config)
    prior_capital = {}
    for i, session in enumerate(sessions):
        day = load_day(args.data, manifest, session)
        day_signals = signals(day, config)
        date = session["date"]
        phase = ["development", "development", "development", "validation", "holdout"][i]
        print(date, phase, len(day_signals), "raw signals", flush=True)
        tests = dict(fixed)
        if i < 4:
            indices = range(len(search)) if i < 3 else shortlist
            tests.update({f"search-{j}": (search[j], "baseline", False) for j in indices})
        else:
            tests.update({f"selected-{key}": (frozen, key, False) for key in CASES})
        for label, (cfg, case, reduced) in tests.items():
            selected = [signal for signal in day_signals if signal.symbol in LIQUID_TEN] if reduced else day_signals
            tape = {s: value for s, value in day.items() if s in LIQUID_TEN} if reduced else day
            capital = prior_capital.get(label, cfg["capital"])
            result = Replay(tape, cfg, CASES[case], capital=capital).run(selected)
            save(ledgers / f"{date}-{label}.json", {k: result[k] for k in ("orders", "trades", "equity")})
            row = summary(result, date)
            report[phase].setdefault(label, []).append(row)
            prior_capital[label] = row["end"]
            if not row["complete"]:
                raise ValueError(f"Unresolved inventory on {date}, {label}: {row['open_symbols']}")
        if i == 2:
            pool = {name: rows for name, rows in report["development"].items() if name.startswith("search-")}
            shortlist = [int(name.split("-")[1]) for name in rank(pool)[:3]]
        if i == 3:
            candidates = {name: rows for name, rows in report["validation"].items() if name.startswith("search-")}
            choice = rank(candidates)[0]
            frozen = search[int(choice.split("-")[1])]
            report["selection"] = dict(development_shortlist=shortlist, selected=choice, parameters=frozen,
                                       rule="Largest net P&L, then worst daily P&L, then lower drawdown")
            save(args.output / "frozen.json", report["selection"])
        save(args.output / "study.json", report)
        del day, tape
    with (args.output / "equity.csv").open("w", newline="") as stream:
        writer = csv.writer(stream)
        writer.writerow(["strategy", "date", "phase", "start", "end", "realized", "unrealized"])
        for phase in ("development", "validation", "holdout"):
            for name, days in report[phase].items():
                for row in days:
                    writer.writerow([name, row["date"], phase, *(row[k] for k in ("start", "end", "realized", "unrealized"))])
    print("Frozen holdout", {k: (v[0]["round_trips"], round(v[0]["net"], 4)) for k, v in report["holdout"].items()
                            if k.startswith("selected-")}, flush=True)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--data", type=Path, default=ROOT)
    parser.add_argument("--config", type=Path, default=Path("config/scalping.json"))
    parser.add_argument("--output", type=Path, required=True)
    run(parser.parse_args())


if __name__ == "__main__":
    main()
