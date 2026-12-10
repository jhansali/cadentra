"""Replay historical strategies against verified Alpaca quote snapshots."""

import argparse
from concurrent.futures import ProcessPoolExecutor
from dataclasses import asdict, dataclass, replace
from datetime import date
from decimal import Decimal, InvalidOperation
import gzip
import hashlib
from heapq import merge
import json
from pathlib import Path
import sys

from .aapl_dip import (
    DIP_AMOUNT, ENTRY_BUDGET as DIP_ENTRY_BUDGET, HIGH_LOOKBACK_MINUTES, PROFIT_PER_SHARE, RECOVERY_AMOUNT,
    RECOVERY_MINUTES, SYMBOL as AAPL_SYMBOL, VWAP_TREND_MINUTES, DipReplay, aapl_dip_policy,
)
from .backtest import (
    BPS, DEFAULT_REBOUND_SCAN_MINUTES, FLATTEN_SECONDS_BEFORE_CLOSE, FRACTIONAL_SHARE_STEP, EntryForecast, FeeSchedule,
    Policy, Quote, Replay, Session, momentum_band, replay, timestamp_ns,
)
from .late_day import (
    ENTRY_LOOKBACK_SECONDS, ENTRY_SECONDS_BEFORE_CLOSE, OPENING_SECONDS, OPEN_REFERENCE_SECONDS, LateDayReplay,
    TargetStopLateDayReplay, target_stop_policy,
)
from .rebound import (
    REBOUND_LOOKBACK_SECONDS, SCAN_INTERVALS_MINUTES, SCAN_START_MINUTES, STOCK_REFERENCE_MINUTES,
    IntradayReboundReplay, ReboundReplay,
)
from .s1_data import benchmark_windows, validate_benchmark
from .vwap import BAR_DELAY_MINUTES, VWAP_MAX_ENTRY_ATTEMPTS, VWAP_SCAN_MINUTES, VWAPPullbackReplay
from .vwap_data import validate_bars


D = Decimal
FEE_SOURCE = "https://files.alpaca.markets/disclosures/library/BrokFeeSched.pdf"
FEE_FROM = date(2026, 11, 17)
FEE_THROUGH = date(2026, 12, 2)
ALPACA_RETAIL_EQUITY = FeeSchedule(D("0.0000206"), D("0"), D("0.000003"))
SUBSECTORS = {
    "AAPL": "computer hardware",
    "ADBE": "application software",
    "ADI": "semiconductors",
    "AKAM": "internet infrastructure",
    "AMAT": "semiconductor equipment",
    "AMD": "semiconductors",
    "AVGO": "semiconductors",
    "CDNS": "chip design software",
    "CRWD": "cybersecurity",
    "CSCO": "networking",
    "DDOG": "cloud software",
    "FTNT": "cybersecurity",
    "GEN": "cybersecurity",
    "INTC": "semiconductors",
    "INTU": "application software",
    "KLAC": "semiconductor equipment",
    "LRCX": "semiconductor equipment",
    "MRVL": "semiconductors",
    "MSFT": "application software",
    "MU": "semiconductors",
    "NVDA": "semiconductors",
    "ON": "semiconductors",
    "PANW": "cybersecurity",
    "PLTR": "application software",
    "QCOM": "semiconductors",
    "SMCI": "computer hardware",
    "SNPS": "chip design software",
    "TXN": "semiconductors",
    "WDC": "computer hardware",
    "ZS": "cybersecurity",
}
SCENARIOS = {
    "base": (Policy(), 50),
    "stress": (replace(Policy(), latency_ms=750, slippage_bps=D("3"), participation=D("0.05")), 100),
}
MOMENTUM_BANDS = ("below_10", "10_to_below_20", "20_or_more")
MIN_BAND_TRADES = 5
FRACTIONAL_ENTRY_NOTIONAL = D("100")


@dataclass(frozen=True, slots=True)
class CompletedMove:
    exit_ns: int
    momentum_bps: Decimal
    gross_move_bps: Decimal
    execution_cost_bps: Decimal


@dataclass(slots=True)
class OpenMove:
    momentum_bps: Decimal
    shares: Decimal = D(0)
    entry_midpoint_value: Decimal = D(0)
    exit_midpoint_value: Decimal = D(0)
    execution_cost: Decimal = D(0)


def completed_moves(fills: list[dict], entry_momentum: dict[int, Decimal]) -> list[CompletedMove]:
    entries = {}
    samples = []
    for fill in fills:
        symbol = fill["symbol"]
        quantity = fill["quantity"]
        notional = fill["price"] * quantity
        cost = fill["spread_cost"] + fill["slippage_cost"]
        if fill["side"] == "buy":
            if symbol not in entries:
                entries[symbol] = OpenMove(entry_momentum[fill["order_id"]])
            move = entries[symbol]
            move.shares += quantity
            move.entry_midpoint_value += notional - cost
        else:
            move = entries[symbol]
            move.shares -= quantity
            if move.shares < 0:
                raise ValueError(f"Cost-gate calibration sell exceeds inventory for {symbol}")
            move.exit_midpoint_value += notional + cost
        move.execution_cost += cost
        if not move.shares:
            entry = move.entry_midpoint_value
            samples.append(CompletedMove(fill["event_ns"], move.momentum_bps,
                                         (move.exit_midpoint_value / entry - 1) * BPS,
                                         move.execution_cost / entry * BPS))
            del entries[symbol]
    return samples


def fit_entry_forecasts(samples: list[CompletedMove], sessions: list[Session], *, pooled: bool = False) -> tuple[dict, dict]:
    forecasts = {}
    diagnostics = {}
    for session in sessions:
        observed = {band: [] for band in (("all",) if pooled else MOMENTUM_BANDS)}
        for sample in samples:
            if sample.exit_ns < session.open_ns:
                band = "all" if pooled else momentum_band(sample.momentum_bps)
                observed[band].append(sample)
        estimates = {
            band: EntryForecast(sum(move.gross_move_bps for move in moves) / len(moves),
                                sum(move.execution_cost_bps for move in moves) / len(moves))
            for band, moves in observed.items() if len(moves) >= MIN_BAND_TRADES
        }
        forecasts[session.day] = estimates
        diagnostics[session.day.isoformat()] = {
            band: dict(trades=len(moves), forecast=asdict(estimates[band]) if band in estimates else None)
            for band, moves in observed.items()
        }
    return forecasts, diagnostics


def sha256(path: Path) -> str:
    with path.open("rb") as file:
        return hashlib.file_digest(file, "sha256").hexdigest()


def decode_quote(row: list, lag_ns: int) -> Quote:
    symbol, stamp, bid, ask, bid_size, ask_size, conditions = row
    event_time = timestamp_ns(stamp)
    # An invalid quote removes the prior book and its displayed liquidity.
    if conditions and any(condition not in {"R", " "} for condition in conditions):
        bid_size = ask_size = 0
    return Quote(symbol, event_time, event_time + lag_ns, D(bid), D(ask), bid_size, ask_size)


def iter_quotes(path: Path, lag_ms: int, expected_symbol: str | None = None):
    lag_ns = lag_ms * 1_000_000
    previous = -1
    with gzip.open(path, "rt", encoding="utf-8") as file:
        for line in file:
            quote = decode_quote(json.loads(line), lag_ns)
            if expected_symbol is not None and (quote.symbol != expected_symbol or quote.event_ns < previous):
                raise ValueError(f"Unexpected symbol or out-of-order quotes in {path.name}")
            previous = quote.event_ns
            yield quote


def quote_order(quote: Quote) -> tuple[int, str]:
    return quote.available_ns, quote.symbol


def load_quotes(path: Path, lag_ms: int) -> list[Quote]:
    return sorted(iter_quotes(path, lag_ms), key=quote_order)


def session_quotes(session: Session, snapshots: Path | dict[str, Path], lag: int,
                   benchmark_seconds: int | None, benchmark_rows=()):
    if isinstance(snapshots, Path):
        return load_quotes(snapshots, lag)
    if "QQQ" not in snapshots:
        return merge(*(iter_quotes(path, lag, symbol) for symbol, path in snapshots.items()), key=quote_order)
    benchmark = list(iter_quotes(snapshots["QQQ"], lag, "QQQ"))
    if benchmark_seconds:
        edge_ns = benchmark_seconds * 1_000_000_000
        usable = [quote.event_ns for quote in benchmark if quote.valid and
                  session.open_ns <= quote.event_ns <= quote.available_ns < session.close_ns]
        if (not usable or usable[0] > session.open_ns + edge_ns or
                usable[-1] < session.close_ns - edge_ns):
            raise ValueError(f"QQQ lacks valid benchmark quotes at a session edge on {session.day}")
    streams = [iter_quotes(path, lag, symbol) for symbol, path in snapshots.items() if symbol != "QQQ"]
    if benchmark_rows:
        lag_ns = lag * 1_000_000
        streams.append((decode_quote(row, lag_ns) for row in benchmark_rows))
    return merge(*streams, benchmark, key=quote_order)


def load_manifest(path: Path, holdout_start: date, *, only_symbol: str | None = None,
                  stocks_only: bool = False, freeze_fees: bool = False) -> tuple[dict, dict]:
    with path.open() as file:
        manifest = json.load(file)
    if manifest.get("feed") not in {"iex", "sip"} or manifest.get("size_unit") != "shares":
        raise ValueError("Expected Alpaca IEX or SIP quotes with sizes expressed in shares")
    windows: dict[str, list[tuple[Session, Path | dict[str, Path]]]] = {"development": [], "holdout": []}
    prior_day = None
    for row in manifest["sessions"]:
        day = date.fromisoformat(row["date"])
        if prior_day is not None and day <= prior_day:
            raise ValueError(f"Out-of-order session: {day}")
        if not freeze_fees and not FEE_FROM <= day <= FEE_THROUGH:
            raise ValueError(f"Date outside the verified fee window: {day}. Use --freeze-research-fees to apply the same model.")
        prior_day = day
        universe = frozenset(row["universe"])
        if not universe or universe - SUBSECTORS.keys():
            raise ValueError(f"Missing a research subsector classification for {day}")
        if only_symbol is not None:
            if only_symbol not in universe or "files" not in row:
                raise ValueError(f"Missing the sharded {only_symbol} quote stream for {day}")
            universe = frozenset({only_symbol})
        if stocks_only and "files" not in row:
            raise ValueError(f"Expected a sharded stock manifest for {day}")
        opened = timestamp_ns(row["open"])
        closed = timestamp_ns(row["close"])
        settles = date.fromisoformat(row["settles"])
        if opened >= closed or settles <= day:
            raise ValueError(f"Invalid calendar or settlement information for {day}")
        if "files" in row:
            quotes = {}
            for item in row["files"]:
                symbol = item["symbol"]
                if (only_symbol is not None and symbol != only_symbol) or (stocks_only and symbol == "QQQ"):
                    continue
                filename = path.parent / item["file"]
                if symbol in quotes or sha256(filename) != item["sha256"]:
                    raise ValueError(f"Duplicate symbol or checksum mismatch for {day} {symbol}")
                quotes[symbol] = filename
            expected = universe if only_symbol is not None or stocks_only else universe | {"QQQ"}
            if quotes.keys() != expected:
                raise ValueError(f"Missing or unexpected symbol streams for {day}")
        else:
            quotes = path.parent / row["file"]
            if sha256(quotes) != row["sha256"]:
                raise ValueError(f"Quote snapshot checksum mismatch for {day}")
        period = "development" if day < holdout_start else "holdout"
        windows[period].append((Session(day, opened, closed, settles, universe), quotes))
    if not all(windows.values()):
        raise ValueError("Choose a chronological holdout start that leaves sessions in both windows")
    return manifest, windows


def replay_inputs(inputs, policy, lag, benchmark_seconds, *, benchmark_rows_by_day=None, **kwargs):
    rows = benchmark_rows_by_day or {}
    stream = ((session, session_quotes(session, snapshots, lag, benchmark_seconds, rows.get(session.day.isoformat(), ())))
              for session, snapshots in inputs)
    result = replay(stream, policy, ALPACA_RETAIL_EQUITY, SUBSECTORS, **kwargs)
    result["requested_sessions"] = len(inputs)
    runner_type = kwargs.get("runner_type", Replay)
    if issubclass(runner_type, ReboundReplay):
        decisions = [day.get("rebound_checks", [day["rebound_decision"]]) for day in result["days"]]
        regimes = [[check.get("market_below_open") for check in day] for day in decisions]
        comparison = dict(sessions=sum(True in day for day in regimes),
                          unknown_regime_sessions=sum(all(regime is None for regime in day) for day in regimes),
                          cash_pnl=D(0), strategy_pnl=result["net_pnl"])
        if runner_type.scan:
            comparison.update(scheduled_checks=sum(map(len, regimes)),
                              down_checks=sum(day.count(True) for day in regimes))
        result["down_market_comparison"] = comparison
    if runner_type is VWAPPullbackReplay:
        checks_by_day = [day["vwap_checks"] for day in result["days"]]
        result["up_market_comparison"] = dict(
            sessions=sum(any(check.get("market_above_open") for check in day) for day in checks_by_day),
            scheduled_checks=sum(map(len, checks_by_day)),
            up_checks=sum(check.get("market_above_open") is True for day in checks_by_day for check in day),
            cash_pnl=D(0), strategy_pnl=result["net_pnl"],
        )
    return result


def run_window(task):
    scenario, name, policy, lag, inputs, benchmark_seconds, replay_options = task
    result = replay_inputs(inputs, policy, lag, benchmark_seconds, **replay_options)
    return scenario, name, result


def run_cost_gated_scenario(task):
    scenario, policy, lag, windows, benchmark_seconds, replay_options = task
    entry_momentum = {}
    calibration = replay_inputs(windows["development"], policy, lag, benchmark_seconds,
                                entry_momentum=entry_momentum, **replay_options)
    if not calibration["complete"] or calibration["sessions"] != len(windows["development"]):
        raise ValueError(f"Incomplete development calibration in {scenario}")
    samples = completed_moves(calibration["fills"], entry_momentum)
    sessions = [session for inputs in windows.values() for session, _ in inputs]
    runner_type = replay_options.get("runner_type", Replay)
    forecasts, diagnostics = fit_entry_forecasts(samples, sessions, pooled=issubclass(runner_type, LateDayReplay))
    evidence = dict(source_sessions=[session.day.isoformat() for session, _ in windows["development"]],
                    completed_trades=len(samples), forecasts_by_session=diagnostics)
    results = {name: replay_inputs(inputs, policy, lag, benchmark_seconds, entry_forecasts=forecasts, **replay_options)
               for name, inputs in windows.items()}
    return scenario, evidence, results


def print_window(scenario, name, result):
    summary = (f"{scenario}/{name}: {result['sessions']}/{result['requested_sessions']} windows, "
               f"{result['round_trips']} round trips, net P&L {result['net_pnl']:.2f} USD, "
               f"complete={result['complete']}")
    comparison = result.get("down_market_comparison")
    if comparison is not None:
        summary += f", {comparison['sessions']} QQQ-down sessions, cash P&L {comparison['cash_pnl']:.2f} USD"
    if (comparison := result.get("up_market_comparison")) is not None:
        summary += f", {comparison['sessions']} QQQ-up sessions, cash P&L {comparison['cash_pnl']:.2f} USD"
    print(summary, flush=True)


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("manifest", type=Path)
    parser.add_argument("--holdout-start", required=True, type=date.fromisoformat)
    parser.add_argument("--output", required=True, type=Path)
    parser.add_argument("--replay-workers", type=int, choices=range(1, 5), default=1)
    parser.add_argument("--cost-gate", action="store_true", help="Require a development estimate above round-trip costs")
    parser.add_argument("--strategy",
                        choices=("s0", "s1", "rebound", "vwap-pullback", "aapl-dip", "single-stock-dip", "basket-dip"),
                        default="s0")
    parser.add_argument("--dip-symbol", type=str.upper, help="Ticker for --strategy single-stock-dip")
    parser.add_argument("--rising-vwap", action="store_true",
                        help=f"Require session VWAP to exceed its value {VWAP_TREND_MINUTES} minutes earlier")
    parser.add_argument("--freeze-research-fees", action="store_true",
                        help="Apply the existing fee model as an assumption outside its verified research window")
    parser.add_argument("--benchmark", "--s1-benchmark", type=Path,
                        help="Supplemental QQQ SIP quotes created by trading_engine.s1_data")
    parser.add_argument("--s1-exit", choices=("target-stop", "original-stop"),
                        help="Use +0.20%% / -0.15%% (default) or the original -0.05%% stop")
    parser.add_argument("--s1-fractional", action="store_true", help="Size S1 buys up to $100 using fractional shares")
    parser.add_argument("--rebound-scan", action="store_true", help="Check for rebounds throughout the regular session")
    parser.add_argument("--rebound-scan-minutes", type=int, choices=SCAN_INTERVALS_MINUTES,
                        help="Rebound check spacing when using --rebound-scan (default 30)")
    parser.add_argument("--rebound-max-entries", type=int,
                        help="Maximum buy attempts per session for the rebound scan (default 1)")
    parser.add_argument("--vwap-bars", type=Path, help="SIP minute bars saved by trading_engine.vwap_data")
    parser.add_argument("--aapl-stop-per-share", help="Dollar decline from the AAPL entry fill that triggers a stop")
    args = parser.parse_args()
    late_day = args.strategy != "s0"
    rebound = args.strategy == "rebound"
    vwap = args.strategy == "vwap-pullback"
    if (args.strategy == "single-stock-dip") != (args.dip_symbol is not None):
        parser.error("Specify --dip-symbol with --strategy single-stock-dip")
    basket_dip = args.strategy == "basket-dip"
    if args.rising_vwap and not basket_dip:
        parser.error("--rising-vwap requires --strategy basket-dip")
    dip_symbol = AAPL_SYMBOL if args.strategy == "aapl-dip" else args.dip_symbol
    dip = basket_dip or dip_symbol is not None
    aapl_stop = None
    if args.aapl_stop_per_share is not None:
        if args.strategy != "aapl-dip":
            parser.error("--aapl-stop-per-share requires --strategy aapl-dip")
        try:
            aapl_stop = D(args.aapl_stop_per_share)
        except InvalidOperation:
            parser.error("--aapl-stop-per-share must be a positive dollar amount")
        if not aapl_stop.is_finite() or aapl_stop <= 0:
            parser.error("--aapl-stop-per-share must be a positive dollar amount")
    uses_benchmark = late_day and not dip
    if uses_benchmark != (args.benchmark is not None):
        parser.error("--benchmark is used by S1, rebound and VWAP pullback")
    if (vwap or dip) != (args.vwap_bars is not None):
        parser.error("--vwap-bars is required for VWAP pullback and dip strategies")
    if args.strategy != "s1" and (args.s1_exit is not None or args.s1_fractional):
        parser.error("--s1-exit and --s1-fractional are only used by S1")
    if args.rebound_scan and not rebound:
        parser.error("--rebound-scan requires --strategy rebound")
    if args.rebound_scan_minutes is not None and not args.rebound_scan:
        parser.error("--rebound-scan-minutes requires --rebound-scan")
    if args.rebound_max_entries is not None and (not args.rebound_scan or args.rebound_max_entries < 1):
        parser.error("--rebound-max-entries requires --rebound-scan and a positive integer")
    if args.output.exists():
        parser.error("Output path already exists")
    try:
        manifest, windows = load_manifest(args.manifest, args.holdout_start, only_symbol=dip_symbol,
                                          stocks_only=basket_dip, freeze_fees=args.freeze_research_fees)
        manifest_digest = sha256(args.manifest)
        s1_exit = args.s1_exit or "target-stop"
        use_target = late_day and s1_exit == "target-stop"
        use_fractional = args.s1_fractional or rebound or vwap
        scan_minutes = (args.rebound_scan_minutes or DEFAULT_REBOUND_SCAN_MINUTES) if args.rebound_scan else None
        max_entry_attempts = args.rebound_max_entries or 1
        if vwap:
            scan_minutes = VWAP_SCAN_MINUTES
            max_entry_attempts = VWAP_MAX_ENTRY_ATTEMPTS
        sizing = "usd100-fractional" if use_fractional else "one-share"
        strategy = f"S1-v2-qqq-relative-{sizing}-{s1_exit}" if late_day else "S0-v4-one-share"
        if rebound:
            strategy = "rebound-v1-usd100-fractional-target-stop"
            if args.rebound_scan:
                strategy += "-intraday-scan"
                if scan_minutes != DEFAULT_REBOUND_SCAN_MINUTES:
                    strategy += f"-{scan_minutes}min"
                if args.rebound_max_entries is not None and args.rebound_max_entries > 1:
                    strategy += f"-max{args.rebound_max_entries}"
        if vwap:
            strategy = "vwap-pullback-v1-usd100-fractional-15min-max3"
        if dip:
            scope = "basket" if basket_dip else dip_symbol.lower()
            strategy = f"{scope}-dip-v2-usd3000-fractional-reuse-50c-target"
            if aapl_stop is not None:
                strategy += "-absolute-stop"
            if args.rising_vwap:
                strategy += "-rising-vwap"
        if args.cost_gate:
            strategy += "-cost-gated"
        report = dict(strategy=strategy, feed=manifest["feed"], manifest_sha256=manifest_digest,
                      implementation_sha256={Path(__file__).name: sha256(Path(__file__)),
                                              "backtest.py": sha256(Path(__file__).with_name("backtest.py"))},
                      python=sys.version.split()[0], fee_source=FEE_SOURCE,
                      fee_schedule=asdict(ALPACA_RETAIL_EQUITY),
                      verified_fee_window=[FEE_FROM.isoformat(), FEE_THROUGH.isoformat()],
                      opening_minutes=manifest.get("opening_minutes"),
                      universe=sorted({symbol for row in manifest["sessions"] for symbol in row["universe"]}),
                      input_sessions=[{field: row[field] for field in ("date", "open", "close", "quote_counts")}
                                      for row in manifest["sessions"]],
                      benchmark_edge_seconds=manifest.get("benchmark_edge_seconds"),
                      holdout_start=args.holdout_start.isoformat(),
                      data_limitations=["Fixed small research basket, without a historical universe reconstruction",
                                        "Historical exchange timestamps plus modeled availability delay",
                                        "Top-of-book proxy without queue priority, hidden liquidity or halt events",
                                        "Opening-window runs cover only the declared interval, with an early research flatten",
                                        "QQQ comparison is a midpoint price return without dividends or fees"],
                      scenarios={})
        if args.freeze_research_fees:
            report["fee_dates_outside_verified_window"] = [
                row["date"] for row in report["input_sessions"]
                if not FEE_FROM <= date.fromisoformat(row["date"]) <= FEE_THROUGH
            ]
            if report["fee_dates_outside_verified_window"]:
                report["data_limitations"].append(
                    "The original fee model is held fixed for comparison outside its verified research window"
                )
        if manifest.get("opening_minutes") is None:
            report["data_limitations"].remove("Opening-window runs cover only the declared interval, with an early research flatten")
        if dip:
            if manifest["feed"] != "sip" or manifest.get("opening_minutes") is not None:
                raise ValueError("Dip strategies require a full-session SIP manifest")
            if dip_symbol is not None:
                report["universe"] = [dip_symbol]
            report["benchmark_edge_seconds"] = None
            for row in report["input_sessions"]:
                row["quote_counts"] = {symbol: row["quote_counts"][symbol] for symbol in report["universe"]
                                       if symbol in row["quote_counts"]}
            report["data_limitations"].remove("QQQ comparison is a midpoint price return without dividends or fees")
        replay_options = {}
        if uses_benchmark:
            benchmark_bytes = args.benchmark.read_bytes()
            windows_by_day = benchmark_windows(manifest, rebound=rebound, scan_minutes=scan_minutes)
            benchmark_rows = validate_benchmark(json.loads(benchmark_bytes), windows_by_day, manifest_digest)
            runner_type = TargetStopLateDayReplay if use_target else LateDayReplay
            if rebound:
                runner_type = IntradayReboundReplay if args.rebound_scan else ReboundReplay
            if vwap:
                runner_type = VWAPPullbackReplay
            replay_options = dict(runner_type=runner_type, benchmark_rows_by_day=benchmark_rows)
            benchmark_key = f"{args.strategy}_benchmark_sha256" if not vwap else "vwap_benchmark_sha256"
            report[benchmark_key] = hashlib.sha256(benchmark_bytes).hexdigest()
            implementation = ["late_day.py", "s1_data.py"]
            if rebound or vwap:
                implementation.append("rebound.py")
            if vwap:
                implementation.extend(("vwap.py", "vwap_data.py"))
            for filename in implementation:
                report["implementation_sha256"][filename] = sha256(Path(__file__).with_name(filename))
            report["strategy_rules"] = dict(open_reference_seconds=OPEN_REFERENCE_SECONDS,
                                            entry_seconds_before_close=ENTRY_SECONDS_BEFORE_CLOSE,
                                            exit_profile=s1_exit,
                                            flatten_seconds_before_close=FLATTEN_SECONDS_BEFORE_CLOSE,
                                            max_entry_attempts_per_session=max_entry_attempts)
            if rebound:
                report["strategy_rules"].update(qqq_must_be_below_open=True,
                                                qqq_positive_lookback_seconds=REBOUND_LOOKBACK_SECONDS,
                                                stock_reference_minutes=STOCK_REFERENCE_MINUTES,
                                                stock_reference_ends_seconds_before_entry=REBOUND_LOOKBACK_SECONDS,
                                                stock_requires_all_reference_minutes=True,
                                                stock_selection="Largest percentage above reference midpoint high")
                if args.rebound_scan:
                    report["strategy_rules"].update(scan_interval_minutes=scan_minutes,
                                                    first_check_minutes_after_open=SCAN_START_MINUTES,
                                                    down_market_session="QQQ below its open at any scheduled check")
            elif vwap:
                bars_bytes = args.vwap_bars.read_bytes()
                minute_bars = validate_bars(json.loads(bars_bytes), manifest, manifest_digest)
                replay_options["runner_options"] = dict(minute_bars_by_day=minute_bars)
                report["vwap_bars_sha256"] = hashlib.sha256(bars_bytes).hexdigest()
                report["strategy_rules"].update(scan_interval_minutes=scan_minutes,
                                                first_check_minutes_after_open=SCAN_START_MINUTES,
                                                qqq_must_be_above_open=True, stock_must_outperform_qqq=True,
                                                stock_cross_lookback_seconds=REBOUND_LOOKBACK_SECONDS,
                                                vwap_bar_delay_after_close_minutes=BAR_DELAY_MINUTES,
                                                vwap_requires_contiguous_minute_bars=True,
                                                stock_selection="Largest return above QQQ since the open")
                report["data_limitations"].extend([
                    "Bar-based session VWAP weights Alpaca per-minute VWAP by published volume, which can include trades excluded from the VWAP field",
                    "Historical minute bars can reflect later corrections and lack publication history",
                ])
            else:
                report["strategy_rules"].update(opening_seconds=OPENING_SECONDS,
                                                entry_stock_lookback_seconds=ENTRY_LOOKBACK_SECONDS,
                                                entry_requires_positive_stock_return=True)
        if dip:
            bars_bytes = args.vwap_bars.read_bytes()
            minute_bars = validate_bars(json.loads(bars_bytes), manifest, manifest_digest, only_symbol=dip_symbol)
            replay_options = dict(runner_type=DipReplay, runner_options=dict(
                minute_bars_by_day=minute_bars, symbol=dip_symbol, rising_vwap=args.rising_vwap,
            ))
            for filename in ("aapl_dip.py", "late_day.py", "rebound.py", "vwap.py", "vwap_data.py"):
                report["implementation_sha256"][filename] = sha256(Path(__file__).with_name(filename))
            report["vwap_bars_sha256"] = hashlib.sha256(bars_bytes).hexdigest()
            report["strategy_rules"] = dict(
                scan_interval_minutes=1, first_check_minutes_after_open=SCAN_START_MINUTES,
                entry_seconds_before_close=ENTRY_SECONDS_BEFORE_CLOSE,
                flatten_seconds_before_close=FLATTEN_SECONDS_BEFORE_CLOSE,
                high_lookback_minutes=HIGH_LOOKBACK_MINUTES, dip_per_share_usd=DIP_AMOUNT,
                recovery_per_share_usd=RECOVERY_AMOUNT, recovery_deadline_minutes=RECOVERY_MINUTES,
                entry_notional_cap_usd=DIP_ENTRY_BUDGET, share_step=FRACTIONAL_SHARE_STEP,
                resting_sell_limit_above_entry_per_share_usd=PROFIT_PER_SHARE,
                vwap_bar_delay_after_close_minutes=BAR_DELAY_MINUTES, reuse_confirmed_sale_proceeds=True,
            )
            if aapl_stop is not None:
                report["strategy_rules"]["stop_trigger_below_entry_per_share_usd"] = aapl_stop
            if basket_dip:
                report["strategy_rules"].update(
                    rising_vwap_lookback_minutes=VWAP_TREND_MINUTES if args.rising_vwap else None,
                    stock_selection="Largest percentage rebound from dip low, breaking ties by ticker",
                )
            report["data_limitations"].extend([
                "The replay makes confirmed sale proceeds reusable for entries while tracking unsettled balances",
                f"Fractional fills assume {dip_symbol or 'basket'} eligibility and reuse the existing quote fill model",
                "VWAP is estimated from historical Alpaca minute bars and published volume",
                "Resting sell limits use the existing quote and liquidity proxy for fills",
            ])
        scenarios = SCENARIOS
        if dip:
            scenarios = {name: (aapl_dip_policy(policy, stop_per_share=aapl_stop), lag)
                         for name, (policy, lag) in SCENARIOS.items()}
        elif use_target:
            scenarios = {name: (target_stop_policy(policy), lag) for name, (policy, lag) in SCENARIOS.items()}
        if use_fractional:
            scenarios = {name: (replace(policy, entry_notional=FRACTIONAL_ENTRY_NOTIONAL), lag)
                         for name, (policy, lag) in scenarios.items()}
            report["strategy_rules"].update(entry_notional_cap_usd=FRACTIONAL_ENTRY_NOTIONAL,
                                            share_step=FRACTIONAL_SHARE_STEP)
            report["data_limitations"].append("Fractional fills use the same quote model and assume basket eligibility")
        if args.rebound_max_entries is not None or vwap:
            scenarios = {name: (replace(policy, rebound_max_entry_attempts=max_entry_attempts), lag)
                         for name, (policy, lag) in scenarios.items()}
        if scan_minutes is not None:
            scenarios = {name: (replace(policy, rebound_scan_minutes=scan_minutes), lag)
                         for name, (policy, lag) in scenarios.items()}
        for scenario, (policy, lag) in scenarios.items():
            effective_policy = asdict(policy)
            del effective_policy["rebound_max_entry_attempts"]
            del effective_policy["rebound_scan_minutes"]
            if not dip:
                del effective_policy["reuse_sale_proceeds"]
                del effective_policy["size_entry_to_budget"]
            if policy.entry_notional is None:
                del effective_policy["entry_notional"]
            if policy.stop_loss_per_share is None:
                del effective_policy["stop_loss_per_share"]
            else:
                del effective_policy["stop_loss"]
            if late_day:
                for unused in ("momentum_seconds", "momentum_bps", "time_limit_seconds"):
                    del effective_policy[unused]
                if not use_target or dip:
                    del effective_policy["take_profit"]
            report["scenarios"][scenario] = dict(policy=effective_policy, feed_delay_ms=lag, windows={})
        benchmark_seconds = report["benchmark_edge_seconds"]
        with ProcessPoolExecutor(max_workers=args.replay_workers) as executor:
            run = map if args.replay_workers == 1 else executor.map
            if args.cost_gate:
                cost_gate = dict(cost_estimate="Greater of current spread plus both modeled slippage legs and matching development trades' mean execution cost, plus stand-alone fees",
                                 holdout_rule="Freeze development forecasts before the holdout")
                if late_day:
                    cost_gate.update(minimum_trades=MIN_BAND_TRADES,
                                     calibration="Mean fill-midpoint return of prior ungated development trades")
                else:
                    cost_gate.update(momentum_cutpoints_bps=[10, 20], minimum_trades_per_band=MIN_BAND_TRADES,
                                     calibration="Mean fill-midpoint return of ungated development trades by entry momentum band")
                report["cost_gate"] = cost_gate
                report["data_limitations"].append("Cost-gate forecasts use only completed development fills in the fixed basket")
                tasks = [(scenario, policy, lag, windows, benchmark_seconds, replay_options)
                         for scenario, (policy, lag) in scenarios.items()]
                for scenario, evidence, results in run(run_cost_gated_scenario, tasks):
                    report["scenarios"][scenario].update(calibration=evidence, windows=results)
                    for name, result in results.items():
                        print_window(scenario, name, result)
            else:
                tasks = [(scenario, name, policy, lag, inputs, benchmark_seconds, replay_options)
                         for scenario, (policy, lag) in scenarios.items() for name, inputs in windows.items()]
                for scenario, name, result in run(run_window, tasks):
                    report["scenarios"][scenario]["windows"][name] = result
                    print_window(scenario, name, result)
        args.output.parent.mkdir(parents=True, exist_ok=True)
        with args.output.open("x") as output:
            json.dump(report, output, default=str, indent=2)
            output.write("\n")
    except (OSError, KeyError, ValueError, InvalidOperation) as error:
        sys.exit(str(error))


if __name__ == "__main__":
    main()
