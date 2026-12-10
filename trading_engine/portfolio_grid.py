"""Compare concentrated and parallel long grids with one cash ledger per replay."""

import argparse
from collections.abc import Iterable, Iterator
from concurrent.futures import ProcessPoolExecutor
from dataclasses import asdict, dataclass, field, replace
from datetime import date
from decimal import Decimal as D, ROUND_FLOOR
import json
from pathlib import Path
import sys

from .backtest import CENT, SECOND, ZERO, FeeSchedule, Policy, Position, Quote, Replay, Session, round_trip_cost
from .grid import (
    BUY_CAP, CASH_CAP, ENTRY_CUTOFF_SECONDS, MAX_RANGE_DISPLACEMENT, MIN_RANGE, OPEN_WAIT_SECONDS,
    RANGE_SECONDS, RUNGS, STEP, GridReplay, RollingRange, grid_policy,
)
from .research import ALPACA_RETAIL_EQUITY, FEE_SOURCE, SCENARIOS, load_manifest, print_window, run_window, sha256


TARGET_RETURN = D("0.002")
HOLD_SECONDS = 600
SELECTION_SECONDS = 60
FLOOR_DISTANCE = (len(RUNGS) + 1) * STEP
MODES = {"one-stock": 1, "three-stocks": 3, "five-stocks": 5}
DEFAULT_MODES = ("one-stock", "three-stocks")


def portfolio_policy(policy: Policy, active_stocks: int) -> Policy:
    return replace(grid_policy(policy, hold_seconds=HOLD_SECONDS),
                   entry_notional=min(BUY_CAP, CASH_CAP / active_stocks),
                   max_positions=max(len(RUNGS), active_stocks))


@dataclass(slots=True)
class StockGrid:
    anchor: D | None = None
    range_eligible: bool = False
    floor_broken: bool = False
    prices: RollingRange = field(default_factory=RollingRange)


class PortfolioGridReplay(GridReplay):
    def __init__(self, policy: Policy, fees: FeeSchedule, subsectors: dict[str, str], *, active_stocks: int):
        super().__init__(policy, fees, subsectors, rising=False, target_return=TARGET_RETURN)
        self.active_stock_limit = active_stocks
        self.rungs = RUNGS if active_stocks == 1 else RUNGS[:1]
        self.max_quote_age_ns = self.policy.quote_age_seconds * SECOND
        if policy.entry_notional is None:
            raise ValueError("The portfolio grid requires a per-lot notional cap")
        self.buy_cap = policy.entry_notional

    def session(self, session: Session, quotes: Iterable[Quote]) -> None:
        self.stock_grids = {symbol: StockGrid() for symbol in session.universe}
        self.stock_lots = {symbol: tuple(f"{symbol}:{rung}" for rung in self.rungs) for symbol in session.universe}
        self.symbol_by_lot = {lot: symbol for symbol, lots in self.stock_lots.items() for lot in lots}
        self.cancels: dict[int, tuple[int, str]] = {}
        self.lots: dict[int, str] = {}
        self.selections: list[dict] = []
        self.peak_active_stocks = 0
        self.peak_committed_notional = ZERO
        self.first_check = session.open_ns + OPEN_WAIT_SECONDS * SECOND
        self.last_entry = session.close_ns - ENTRY_CUTOFF_SECONDS * SECOND
        self.market_clock = session.open_ns
        self.clock = session.open_ns
        # Reuse the shared account loop and one set of display books for the whole basket.
        Replay.session(self, session, self.timed_quotes(quotes))
        self.days[-1]["portfolio_grid"] = dict(
            selections=self.selections, lots=self.lots, cancel_requests=self.cancels,
            peak_active_stocks=self.peak_active_stocks, peak_committed_notional=self.peak_committed_notional,
            anchors={symbol: grid.anchor for symbol, grid in sorted(self.stock_grids.items())},
            broken_floors=sorted(symbol for symbol, grid in self.stock_grids.items() if grid.floor_broken),
        )

    def timed_quotes(self, quotes: Iterable[Quote]) -> Iterator[Quote]:
        cutoff = self.first_check
        for quote in quotes:
            # Finish the full snapshot at the cutoff before ranking.
            while cutoff < self.last_entry and cutoff < quote.available_ns:
                self.select(cutoff)
                cutoff += SELECTION_SECONDS * SECOND
            self.clock = quote.available_ns
            self.market_clock = quote.event_ns
            yield quote

    def lot_symbol(self, lot: str) -> str:
        return self.symbol_by_lot[lot]

    def market_value(self, lot: str, position: Position) -> D:
        return Replay.market_value(self, self.lot_symbol(lot), position)

    def cancel_halted_buys(self) -> None:
        self.cancel_entries(self.clock, "risk_halt")

    def cancel_stock_entries(self, symbol: str, now: int, reason: str) -> None:
        for lot in self.stock_lots[symbol]:
            order = self.pending.get(lot)
            if order is not None and order.side == "buy":
                self.request_cancel(order, now, reason)

    def invalidate_quote(self, quote: Quote) -> None:
        Replay.invalidate_quote(self, quote)
        self.stock_grids[quote.symbol].range_eligible = False
        self.cancel_stock_entries(quote.symbol, quote.available_ns, "invalid_quote")

    def process(self, quote: Quote) -> None:
        now, symbol = quote.available_ns, quote.symbol
        grid = self.stock_grids[symbol]
        if now < self.first_check - RANGE_SECONDS * SECOND - self.max_quote_age_ns:
            return
        if not grid.floor_broken and now < self.last_entry and not (self.daily_halted or self.drawdown_halted):
            grid.range_eligible = grid.prices.allows_entry(quote, self.max_quote_age_ns)
        if now < self.first_check:
            return
        if grid.anchor is None:
            grid.anchor = quote.midpoint.quantize(CENT, rounding=ROUND_FLOOR)
        grid.floor_broken |= quote.bid <= grid.anchor - FLOOR_DISTANCE
        lots = self.stock_lots[symbol]
        if not any(lot in self.positions or lot in self.pending for lot in lots):
            return
        self.retire_orders(quote.event_ns)
        if grid.floor_broken or now >= self.last_entry:
            self.cancel_stock_entries(symbol, now, "entry_closed")
        elif not grid.range_eligible:
            self.cancel_stock_entries(symbol, now, "range_ineligible")
        self.mark_exits(quote, boundary_broken=grid.floor_broken)
        self.fill_orders(quote)
        self.mark_exits(quote, boundary_broken=grid.floor_broken)
        for lot in lots:
            position = self.positions.get(lot)
            if position is not None and lot not in self.pending:
                self.place_exit(lot, quote, position)

    def active_symbols(self) -> set[str]:
        return {self.lot_symbol(lot) for lot in self.pending.keys() | self.positions.keys()}

    def eligible_quote(self, symbol: str, cutoff: int) -> Quote | None:
        quote = self.last.get(symbol)
        grid = self.stock_grids[symbol]
        if (quote is None or quote.available_ns > cutoff or cutoff - quote.event_ns > self.max_quote_age_ns
                or grid.anchor is None
                or grid.floor_broken or not grid.range_eligible or not self.entry_quote_eligible(quote)):
            return None
        return quote

    def place_entries(self, quote: Quote, cutoff: int) -> int:
        anchor = self.stock_grids[quote.symbol].anchor
        assert anchor is not None
        added = 0
        for rung, lot in enumerate(self.stock_lots[quote.symbol], start=1):
            limit = anchor - rung * STEP
            if lot in self.pending or lot in self.positions or not ZERO < limit < quote.ask:
                continue
            order = self.place(lot, quote, "buy", "grid_buy", limit, self.entry_size(quote, limit),
                               resting=True, decision_ns=cutoff)
            added += order is not None
        return added

    def select(self, cutoff: int) -> None:
        self.retire_orders(self.market_clock)
        if self.daily_halted or self.drawdown_halted:
            return
        active = self.active_symbols()
        candidates = []
        allocations = {}
        for symbol in sorted(self.stock_grids):
            quote = self.eligible_quote(symbol, cutoff)
            if symbol in active:
                if quote is None:
                    self.cancel_stock_entries(symbol, cutoff, "entry_ineligible")
                elif added := self.place_entries(quote, cutoff):
                    allocations[symbol] = added
                continue
            anchor = self.stock_grids[symbol].anchor
            if quote is None or anchor is None or anchor - STEP >= quote.ask:
                continue
            quantity = self.buy_cap / quote.ask
            cost = round_trip_cost(quote, self.policy, self.fees, quantity=quantity)
            target = quantity * quote.midpoint * TARGET_RETURN
            candidates.append((cost / target, symbol, quote))
        for _, symbol, quote in sorted(candidates):
            if len(active) >= self.active_stock_limit:
                break
            if added := self.place_entries(quote, cutoff):
                allocations[symbol] = added
                active.add(symbol)
        if allocations:
            committed = sum((p.entry_vwap * p.quantity for p in self.positions.values()), ZERO)
            committed += sum((o.limit * o.remaining for o in self.pending.values() if o.side == "buy"), ZERO)
            self.peak_committed_notional = max(self.peak_committed_notional, committed)
            self.peak_active_stocks = max(self.peak_active_stocks, len(active))
            self.selections.append(dict(cutoff_ns=cutoff, orders_by_symbol=allocations))


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("manifest", type=Path)
    parser.add_argument("--holdout-start", type=date.fromisoformat, required=True)
    parser.add_argument("--replay-workers", type=int, choices=range(1, 5), default=1)
    parser.add_argument("--modes", nargs="+", choices=tuple(MODES), default=DEFAULT_MODES,
                        help="Portfolio modes to replay (default: one-stock three-stocks)")
    parser.add_argument("--output", type=Path, required=True)
    args = parser.parse_args()
    if args.output.exists():
        parser.error("Output path already exists")
    try:
        manifest, windows = load_manifest(args.manifest, args.holdout_start, stocks_only=True)
        if manifest["feed"] != "sip" or manifest.get("opening_minutes") is not None:
            raise ValueError("The portfolio grid requires full-session sharded SIP quotes")
        tasks = []
        modes = {}
        for mode in dict.fromkeys(args.modes):
            slots = MODES[mode]
            scenarios = {name: (portfolio_policy(policy, slots), lag)
                         for name, (policy, lag) in SCENARIOS.items()}
            options = dict(runner_type=PortfolioGridReplay, runner_options=dict(active_stocks=slots))
            modes[mode] = dict(active_stock_limit=slots, rungs_per_stock=len(RUNGS) if slots == 1 else 1,
                               buy_cap=scenarios["base"][0].entry_notional,
                               scenarios={name: dict(policy=asdict(policy), feed_delay_ms=lag, windows={})
                                          for name, (policy, lag) in scenarios.items()})
            tasks.extend((f"{mode}/{scenario}", window, policy, lag, inputs, None, options)
                         for scenario, (policy, lag) in scenarios.items() for window, inputs in windows.items())
        report = dict(
            manifest_sha256=sha256(args.manifest), holdout_start=args.holdout_start.isoformat(),
            implementation_sha256={name: sha256(Path(__file__).with_name(name))
                                   for name in ("portfolio_grid.py", "grid.py", "backtest.py", "research.py")},
            universe=sorted({symbol for row in manifest["sessions"] for symbol in row["universe"]}),
            cash_cap=CASH_CAP, step=STEP, floor_distance_usd=FLOOR_DISTANCE,
            profit_target_percent=TARGET_RETURN * 100, hold_seconds=HOLD_SECONDS,
            selector_cadence_seconds=SELECTION_SECONDS,
            selection="Minimum estimated round-trip cost relative to the target; break ties by ticker",
            range_filter=dict(lookback_seconds=RANGE_SECONDS, minimum_width_usd=MIN_RANGE,
                              maximum_net_move_fraction=MAX_RANGE_DISPLACEMENT),
            fee_schedule=asdict(ALPACA_RETAIL_EQUITY), fee_source=FEE_SOURCE,
            assumptions=[
                "Minutes use only quotes available at the decision cutoff; each stock has its own anchor and floor",
                "A pending cancellation and any open lot keep their stock slot and shared cash reservations",
                "Confirmed simulated sale proceeds are reusable, with settlement tracked in the shared ledger",
                "Quote-based fills model spread, slippage, latency and displayed size without exchange queue data",
            ],
            modes=modes,
        )
        caps = {mode["buy_cap"] for mode in modes.values()}
        if len(caps) == 1:
            report["buy_cap"], = caps
        with ProcessPoolExecutor(max_workers=args.replay_workers) as pool:
            results = map(run_window, tasks) if args.replay_workers == 1 else pool.map(run_window, tasks)
            for label, window, result in results:
                mode, scenario = label.split("/")
                modes[mode]["scenarios"][scenario]["windows"][window] = result
                print_window(label, window, result)
        args.output.parent.mkdir(parents=True, exist_ok=True)
        with args.output.open("x") as output:
            json.dump(report, output, default=str, indent=2)
            output.write("\n")
    except (OSError, KeyError, ValueError) as error:
        sys.exit(str(error))


if __name__ == "__main__":
    main()
