"""Replay a three-rung long or cash-collateralized short grid on saved SIP quotes."""

import argparse
from collections import deque
from concurrent.futures import ProcessPoolExecutor
from dataclasses import asdict, replace
from datetime import date
from decimal import Decimal as D, InvalidOperation, ROUND_CEILING, ROUND_FLOOR
import json
from pathlib import Path
import sys

from .backtest import (
    BPS, CENT, FLATTEN_SECONDS_BEFORE_CLOSE, FRACTIONAL_SHARE_STEP, SECOND, ZERO,
    FeeSchedule, Order, Policy, Position, Quote, Replay, Session,
)
from .research import ALPACA_RETAIL_EQUITY, FEE_SOURCE, SCENARIOS, load_manifest, print_window, run_window, sha256


STEP = D("0.20")
CASH_CAP = D("3000")
BUY_CAP = D("1000")
HOLD_SECONDS = 300
TREND_SECONDS = 60
RANGE_SECONDS = 15 * 60
MIN_RANGE = 2 * STEP
MAX_RANGE_DISPLACEMENT = D("0.50")
OPEN_WAIT_SECONDS = 1800
ENTRY_CUTOFF_SECONDS = 1800
RUNGS = ("1", "2", "3")
SHORT_COLLATERAL_BUFFER = D("1.03")
MIN_SHORT_EQUITY = D("2000")
BORROW_LOT = D(100)
BORROW_DAYS = D(360)


def grid_policy(policy: Policy, *, hold_seconds: int = HOLD_SECONDS) -> Policy:
    return replace(policy, initial_cash=CASH_CAP, entry_notional=BUY_CAP, max_positions=len(RUNGS),
                   invested_limit=D(1), subsector_limit=D(1), reuse_sale_proceeds=True,
                   time_limit_seconds=hold_seconds)


class RollingRange:
    def __init__(self) -> None:
        self.history: deque[tuple[int, int, D]] = deque()
        self.highs: deque[tuple[int, D]] = deque()
        self.lows: deque[tuple[int, D]] = deque()

    def allows_entry(self, quote: Quote, max_quote_age_ns: int) -> bool:
        now, midpoint = quote.available_ns, quote.midpoint
        cutoff = now - RANGE_SECONDS * SECOND
        self.history.append((now, quote.event_ns, midpoint))
        while len(self.history) > 1 and self.history[1][0] <= cutoff:
            self.history.popleft()
        for extrema, sign in ((self.highs, 1), (self.lows, -1)):
            while extrema and extrema[0][0] < cutoff:
                extrema.popleft()
            while extrema and sign * (midpoint - extrema[-1][1]) >= ZERO:
                extrema.pop()
            extrema.append((now, midpoint))
        available, event, start = self.history[0]
        if available > cutoff or cutoff - event > max_quote_age_ns:
            return False
        width = max(start, self.highs[0][1]) - min(start, self.lows[0][1])
        return width >= MIN_RANGE and abs(midpoint - start) <= width * MAX_RANGE_DISPLACEMENT


class GridReplay(Replay):
    direction = 1
    entry_side = "buy"
    exit_side = "sell"
    boundary_name = "floor"
    trend_cancel_reason = "not_rising"
    opening_order_reason = "grid_buy"
    anchor_rounding = ROUND_FLOOR
    exit_rounding = ROUND_CEILING

    def __init__(self, policy: Policy, fees: FeeSchedule, subsectors: dict[str, str], *, rising: bool,
                 range_filter: bool = False, lot_stop: bool = False, target_return: D | None = None):
        super().__init__(policy, fees, subsectors)
        self.needs_trend = rising
        self.range_filter = range_filter
        self.lot_stop = lot_stop
        self.target_return = target_return
        self.latency_ns = policy.latency_ms * 1_000_000

    def session(self, session: Session, quotes) -> None:
        self.symbol, = session.universe
        self.anchor = None
        self.entry_limits: dict[str, D] = {}
        self.boundary = ZERO
        self.boundary_broken = False
        self.trend: deque[Quote] = deque()
        self.price_range = RollingRange() if self.range_filter else None
        self.range_eligible_quotes = self.range_checked_quotes = 0
        self.cancels: dict[int, tuple[int, str]] = {}
        self.lots: dict[int, str] = {}
        super().session(session, quotes)
        self.days[-1]["grid"] = {
            "symbol": self.symbol, "anchor": self.anchor, "lots": self.lots, "cancel_requests": self.cancels,
            self.boundary_name: self.boundary if self.entry_limits else None,
            f"{self.boundary_name}_broken": self.boundary_broken,
        }
        if self.range_filter:
            self.days[-1]["grid"].update(range_checked_quotes=self.range_checked_quotes,
                                         range_eligible_quotes=self.range_eligible_quotes)

    def market_value(self, key: str, position: Position) -> D:
        return super().market_value(self.symbol, position)

    def request_cancel(self, order: Order, now: int, reason: str) -> None:
        self.cancels.setdefault(order.id, (now + self.latency_ns, reason))

    def cancel_entries(self, now: int, reason: str) -> None:
        for order in self.pending.values():
            if order.side == self.entry_side:
                self.request_cancel(order, now, reason)

    def cancel_halted_buys(self) -> None:
        self.cancel_entries(self.last[self.symbol].available_ns, "risk_halt")

    def invalidate_quote(self, quote: Quote) -> None:
        super().invalidate_quote(quote)
        self.trend.clear()
        self.cancel_entries(quote.available_ns, "invalid_quote")

    def trend_allows_entry(self, quote: Quote) -> bool:
        if not self.needs_trend:
            return True
        cutoff = quote.available_ns - TREND_SECONDS * SECOND
        self.trend.append(quote)
        while len(self.trend) > 1 and self.trend[1].available_ns <= cutoff:
            self.trend.popleft()
        anchor = self.trend[0]
        return (anchor.available_ns <= cutoff and cutoff - anchor.event_ns <= self.policy.quote_age_seconds * SECOND
                and self.direction * (quote.midpoint - anchor.midpoint) > ZERO)

    def retire_orders(self, event_ns: int) -> None:
        for lot, order in tuple(self.pending.items()):
            cancellation = self.cancels.get(order.id)
            if cancellation is not None and cancellation[0] <= event_ns:
                self.pending.pop(lot).status = cancellation[1]
            elif order.expiry_ns <= event_ns:
                self.pending.pop(lot).status = "expired"

    def lot_symbol(self, lot: str) -> str:
        return self.symbol

    def mark_exits(self, quote: Quote, *, boundary_broken: bool) -> None:
        now = quote.available_ns
        for lot, position in self.positions.items():
            if self.lot_symbol(lot) != quote.symbol:
                continue
            if position.exit_trigger is None:
                if self.daily_halted or self.drawdown_halted:
                    position.exit_trigger = "risk_halt"
                elif boundary_broken:
                    position.exit_trigger = f"grid_{self.boundary_name}"
                elif now >= self.current.close_ns - FLATTEN_SECONDS_BEFORE_CLOSE * SECOND:
                    position.exit_trigger = "session_close"
                elif self.lot_stop and quote.bid <= position.entry_vwap - STEP:
                    position.exit_trigger = "lot_stop"
                elif now - position.started >= self.policy.time_limit_seconds * SECOND:
                    position.exit_trigger = "time_limit"
            order = self.pending.get(lot)
            if position.exit_trigger and order and (order.side == self.entry_side or order.reason == "take_profit"):
                self.request_cancel(order, now, "exit_required")

    def entry_size(self, quote: Quote, limit: D) -> D | int:
        buy_cap = BUY_CAP if self.policy.entry_notional is None else self.policy.entry_notional
        reserved_cost = sum((order.limit * order.remaining for order in self.pending.values()
                             if order.side == "buy"), ZERO)
        reserved_fees = sum((self.fees.charge(ZERO, ZERO, order.remaining) for order in self.pending.values()
                             if order.side == "buy"), ZERO)
        cost_basis = sum((p.entry_vwap * p.quantity for p in self.positions.values()), ZERO)
        entry_fees = self.fees.charge(ZERO, ZERO, buy_cap / limit)
        budget = min(buy_cap, CASH_CAP - cost_basis - reserved_cost,
                     self.available_cash() - self.current_fees() - reserved_cost - reserved_fees - entry_fees)
        return (max(ZERO, budget) / limit).quantize(FRACTIONAL_SHARE_STEP, rounding=ROUND_FLOOR)

    def place(self, lot: str, quote: Quote, side: str, reason: str, limit: D,
              quantity: D | int, *, resting: bool, decision_ns: int | None = None) -> Order | None:
        decided = quote.available_ns if decision_ns is None else decision_ns
        arrival = decided + self.latency_ns
        expiry = self.current.close_ns
        if not resting:
            expiry = min(expiry, arrival + self.policy.order_ttl_seconds * SECOND)
        if lot in self.pending or quantity <= ZERO or limit <= ZERO or decided < quote.available_ns or arrival >= expiry:
            return
        if side == self.exit_side and quantity > self.positions[lot].quantity:
            raise AssertionError("Grid exit exceeds lot inventory")
        order = Order(len(self.orders) + 1, quote.symbol, side, reason, quantity, limit, arrival, expiry, quantity)
        self.pending[lot] = order
        self.orders.append(order)
        self.lots[order.id] = lot
        return order

    def fill_orders(self, quote: Quote) -> None:
        # Give lower-priced sells and higher-priced buys priority within the shared displayed liquidity.
        priority = sorted(((lot, order) for lot, order in self.pending.items() if order.symbol == quote.symbol),
                          key=lambda item: (
                              item[1].side == self.entry_side,
                              -item[1].limit if item[1].side == "buy" else item[1].limit,
                              item[1].id,
                          ))
        for lot, order in priority:
            already_held = lot in self.positions
            before = len(self.fills)
            self.fill(order, quote, inventory_key=lot)
            if len(self.fills) != before:
                self.fills[-1]["lot"] = lot
                if order.side == self.entry_side:
                    if not already_held:
                        self.positions[lot].started = quote.event_ns
                    if lot in self.pending:
                        self.request_cancel(order, quote.available_ns, f"partial_{self.entry_side}_remainder")

    def place_exit(self, lot: str, quote: Quote, position: Position) -> None:
        reason = position.exit_trigger
        if reason:
            exit_quote = quote.bid if self.exit_side == "sell" else quote.ask
            limit = (exit_quote * (1 - self.direction * self.policy.exit_limit_bps / BPS)).quantize(
                CENT, rounding=self.anchor_rounding)
        else:
            entry = position.entry_vwap
            target_move = STEP if self.target_return is None else entry * self.target_return
            limit = (entry + self.direction * target_move).quantize(CENT, rounding=self.exit_rounding)
        self.place(lot, quote, self.exit_side, reason or "take_profit", limit, position.quantity,
                   resting=reason is None)

    def process(self, quote: Quote) -> None:
        now = quote.available_ns
        trend_eligible = self.trend_allows_entry(quote)
        range_eligible = self.price_range is None or self.price_range.allows_entry(
            quote, self.policy.quote_age_seconds * SECOND,
        )
        if now < self.current.open_ns + OPEN_WAIT_SECONDS * SECOND:
            return
        if self.anchor is None:
            self.anchor = quote.midpoint.quantize(CENT, rounding=self.anchor_rounding)
            self.entry_limits = {lot: self.anchor - self.direction * int(lot) * STEP for lot in RUNGS}
            self.boundary = self.entry_limits[RUNGS[-1]] - self.direction * STEP
        exit_quote = quote.bid if self.exit_side == "sell" else quote.ask
        entry_quote = quote.ask if self.entry_side == "buy" else quote.bid
        self.boundary_broken |= self.direction * (exit_quote - self.boundary) <= ZERO
        self.retire_orders(quote.event_ns)
        entry_window = now < self.current.close_ns - ENTRY_CUTOFF_SECONDS * SECOND
        entry_open = entry_window and not self.boundary_broken
        if self.range_filter and entry_open and not self.daily_halted and not self.drawdown_halted:
            self.range_checked_quotes += 1
            self.range_eligible_quotes += range_eligible
        if not entry_open:
            self.cancel_entries(now, "entry_closed")
        elif not trend_eligible:
            self.cancel_entries(now, self.trend_cancel_reason)
        elif not range_eligible:
            self.cancel_entries(now, "range_ineligible")
        self.mark_exits(quote, boundary_broken=self.boundary_broken)
        self.fill_orders(quote)
        self.mark_exits(quote, boundary_broken=self.boundary_broken)

        can_enter = (entry_open and trend_eligible and range_eligible and not self.daily_halted
                     and not self.drawdown_halted and self.entry_quote_eligible(quote))
        for lot, limit in self.entry_limits.items():
            if lot in self.pending:
                continue
            position = self.positions.get(lot)
            if position is not None:
                self.place_exit(lot, quote, position)
            elif can_enter and limit > ZERO and self.direction * (entry_quote - limit) > ZERO:
                self.place(lot, quote, self.entry_side, self.opening_order_reason, limit, self.entry_size(quote, limit),
                           resting=True)


class ShortGridReplay(GridReplay):
    direction = -1
    entry_side = "sell"
    exit_side = "buy"
    boundary_name = "ceiling"
    trend_cancel_reason = "not_falling"
    opening_order_reason = "grid_short"
    anchor_rounding = ROUND_CEILING
    exit_rounding = ROUND_FLOOR

    def __init__(self, policy: Policy, fees: FeeSchedule, subsectors: dict[str, str], *, borrow_apr: D):
        super().__init__(policy, fees, subsectors, rising=True)
        self.borrow_apr = borrow_apr

    def session(self, session: Session, quotes) -> None:
        self.daily_borrow = ZERO
        self.reserve_prices: dict[int, D] = {}
        super().session(session, quotes)
        day = self.days[-1]
        day["borrow_cost"] = self.daily_borrow
        day["trading_fees"] = day["fees"] - self.daily_borrow
        day["restricted_short_proceeds"] = self.open_short_proceeds()

    def current_fees(self) -> D:
        return super().current_fees() + self.daily_borrow

    def market_value(self, key: str, position: Position) -> D:
        quote = self.last.get(self.symbol)
        return position.quantity * (position.entry_vwap - quote.ask) if quote else ZERO

    def open_short_proceeds(self) -> D:
        return sum((p.entry_vwap * p.quantity for p in self.positions.values()), ZERO)

    def borrow_fee(self, shares: D | int, price: D) -> D:
        lots = (shares / BORROW_LOT).to_integral_value(rounding=ROUND_CEILING)
        return (lots * BORROW_LOT * price * self.borrow_apr / BORROW_DAYS).quantize(CENT, rounding=ROUND_CEILING)

    def reserve_price(self, quote: Quote, limit: D) -> D:
        return max(limit, (quote.ask * SHORT_COLLATERAL_BUFFER).quantize(CENT, rounding=ROUND_CEILING))

    def committed_entries(self) -> tuple[D, int, D, D]:
        reserved = fees = highest = ZERO
        shares = 0
        for order in self.pending.values():
            if order.side == self.entry_side:
                price = self.reserve_prices[order.id]
                notional = price * order.remaining
                reserved += notional
                shares += int(order.remaining)
                fees += self.fees.charge(notional, order.remaining, order.remaining)
                highest = max(highest, price)
        return reserved, shares, fees, highest

    def uncommitted_collateral(self, price: D, prospective_shares: int = 0) -> D:
        reserved, shares, entry_fees, highest = self.committed_entries()
        open_shares = sum(int(p.quantity) for p in self.positions.values())
        borrow = max(self.daily_borrow, self.borrow_fee(open_shares + shares + prospective_shares, max(highest, price)))
        unrealized = sum((self.market_value(key, p) for key, p in self.positions.items()), ZERO)
        unused_cash = self.cash + min(ZERO, unrealized) - super().current_fees() - borrow - entry_fees
        return min(CASH_CAP, unused_cash) - self.open_short_proceeds() - reserved

    def entry_size(self, quote: Quote, limit: D) -> int:
        if self.equity() < MIN_SHORT_EQUITY:
            return 0
        reserve_price = self.reserve_price(quote, limit)
        maximum = int(BUY_CAP // reserve_price)
        estimated_fees = self.fees.charge(reserve_price * maximum, maximum, maximum)
        budget = self.uncommitted_collateral(reserve_price, maximum) - estimated_fees
        return max(0, min(maximum, int(budget // reserve_price)))

    def place(self, lot: str, quote: Quote, side: str, reason: str, limit: D,
              quantity: D | int, *, resting: bool, decision_ns: int | None = None) -> Order | None:
        order = super().place(lot, quote, side, reason, limit, quantity, resting=resting, decision_ns=decision_ns)
        if order is not None and side == self.entry_side:
            self.reserve_prices[order.id] = self.reserve_price(quote, limit)
        return order

    def fill(self, order: Order, quote: Quote, *, inventory_key: str | None = None) -> None:
        if inventory_key is None:
            raise ValueError("Short execution requires a grid lot")
        execution = self.execution(order, quote, whole_shares=True)
        if execution is None:
            return
        price, quantity = execution
        position = self.positions.get(inventory_key)
        if order.side == self.entry_side:
            previous_notional = position.entry_value if position else ZERO
            quantity = min(quantity, int((BUY_CAP - previous_notional) // price))
            reserve_price = self.reserve_prices[order.id]
            capacity = self.uncommitted_collateral(price)
            if capacity < ZERO:
                quantity = 0
            if price > reserve_price:
                quantity = min(quantity, int(capacity // (price - reserve_price)))
            if quantity <= 0:
                self.request_cancel(order, quote.available_ns, "risk_budget")
                return
            if position is None:
                position = self.positions[inventory_key] = Position(quote.event_ns)
            value = price * quantity
            position.quantity += quantity
            position.entry_value += value
            position.bought_shares += quantity
            self.sell_notional += value
            self.shares_sold += quantity
            open_shares = sum(int(p.quantity) for p in self.positions.values())
            self.daily_borrow = max(self.daily_borrow, self.borrow_fee(open_shares, max(price, quote.ask)))
        else:
            if position is None or quantity > position.quantity:
                raise AssertionError("Cover exceeds outstanding short shares")
            self.cash += (position.entry_vwap - price) * quantity
            position.quantity -= quantity
            position.sold_value += price * quantity
            if position.quantity == 0:
                self.round_trip_pnl.append(position.entry_value - position.sold_value)
                del self.positions[inventory_key]
        self.record_fill(inventory_key, order, quote, price, quantity)


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("manifest", type=Path)
    parser.add_argument("--symbol", type=str.upper, required=True)
    parser.add_argument("--holdout-start", type=date.fromisoformat, required=True)
    variant = parser.add_mutually_exclusive_group()
    variant.add_argument("--rising", action="store_true", help="Require a rising one-minute midpoint for resting buys")
    variant.add_argument("--short", action="store_true", help="Replay whole-share shorts only on a falling one-minute midpoint")
    variant.add_argument("--range-filter", action="store_true", help="Require a sideways 15-minute midpoint range")
    variant.add_argument("--lot-stop", action="store_true", help="Start exiting a lot when the bid drops 20 cents below its fill")
    parser.add_argument("--borrow-apr", help="Assumed annual borrow rate for --short, as a decimal")
    parser.add_argument("--stress-borrow-apr", help="Annual borrow rate for stress, defaulting to --borrow-apr")
    parser.add_argument("--hold-minutes", type=int, choices=(5, 10), default=HOLD_SECONDS // 60,
                        help="Time after the first lot fill to start a time-limit exit (default: 5)")
    parser.add_argument("--target-percent", help="Long profit target in percent from the actual entry fill (e.g. 0.20)")
    parser.add_argument("--replay-workers", type=int, choices=range(1, 5), default=1)
    parser.add_argument("--output", type=Path, required=True)
    args = parser.parse_args()
    target_percent = None
    if args.target_percent is not None:
        if args.short:
            parser.error("--target-percent applies only to long grids")
        try:
            target_percent = D(args.target_percent)
        except InvalidOperation:
            parser.error("--target-percent must be a finite, positive percentage")
        if not target_percent.is_finite() or target_percent <= ZERO:
            parser.error("--target-percent must be a finite, positive percentage")
    if args.short != (args.borrow_apr is not None) or (args.stress_borrow_apr is not None and not args.short):
        parser.error("--borrow-apr is required for --short; borrow rates apply only to --short")
    rates = {}
    if args.short:
        try:
            rates = {"base": D(args.borrow_apr), "stress": D(args.stress_borrow_apr or args.borrow_apr)}
        except InvalidOperation:
            parser.error("Borrow rates must be finite, nonnegative decimals")
        if any(not rate.is_finite() or rate < ZERO for rate in rates.values()):
            parser.error("Borrow rates must be finite, nonnegative decimals")
    if args.output.exists():
        parser.error("Output path already exists")
    try:
        manifest, windows = load_manifest(args.manifest, args.holdout_start, only_symbol=args.symbol)
        if manifest["feed"] != "sip" or manifest.get("opening_minutes") is not None:
            raise ValueError("The grid requires full-session sharded SIP quotes")
        hold_seconds = args.hold_minutes * 60
        scenarios = {name: (replace(grid_policy(policy, hold_seconds=hold_seconds), reuse_sale_proceeds=not args.short), lag)
                     for name, (policy, lag) in SCENARIOS.items()}
        long_options = dict(runner_type=GridReplay, runner_options=dict(
            rising=args.rising, range_filter=args.range_filter, lot_stop=args.lot_stop,
            target_return=target_percent / 100 if target_percent is not None else None,
        ))
        options = {name: dict(runner_type=ShortGridReplay, runner_options=dict(borrow_apr=rates[name]))
                   if args.short else long_options for name in scenarios}
        tasks = [(name, window, policy, lag, inputs, None, options[name])
                 for name, (policy, lag) in scenarios.items() for window, inputs in windows.items()]
        report = dict(
            symbol=args.symbol, manifest_sha256=sha256(args.manifest), holdout_start=args.holdout_start.isoformat(),
            implementation_sha256={name: sha256(Path(__file__).with_name(name))
                                   for name in ("grid.py", "backtest.py", "research.py")},
            rising=args.rising, lookback_seconds=TREND_SECONDS if args.rising else None,
            step=STEP, buy_cap=BUY_CAP, cash_cap=CASH_CAP, rungs=len(RUNGS), hold_seconds=hold_seconds,
            profit_target=(dict(percent=target_percent) if target_percent is not None else dict(per_share_usd=STEP)),
            open_wait_seconds=OPEN_WAIT_SECONDS, entry_cutoff_seconds=ENTRY_CUTOFF_SECONDS,
            floor_steps_below_anchor=len(RUNGS) + 1, flatten_seconds_before_close=FLATTEN_SECONDS_BEFORE_CLOSE,
            fee_schedule=asdict(ALPACA_RETAIL_EQUITY), fee_source=FEE_SOURCE,
            assumptions=[
                "The first valid midpoint after the 30-minute wait anchors the grid for the entire session",
                "Cancel requests use the scenario's order latency and leave reservations in place until effective",
                "Quote-based fills model spread, slippage, and shared displayed-size participation without exchange queue data",
            ],
            scenarios={name: dict(policy=asdict(policy), feed_delay_ms=lag, windows={})
                       for name, (policy, lag) in scenarios.items()},
        )
        if args.short:
            report.update(
                side="short", signal="falling", lookback_seconds=TREND_SECONDS, share_step=1,
                max_short_notional_per_lot=report.pop("buy_cap"),
                ceiling_steps_above_anchor=report.pop("floor_steps_below_anchor"),
                collateral_ask_multiplier=SHORT_COLLATERAL_BUFFER, min_short_equity=MIN_SHORT_EQUITY,
                borrow_lot=100, borrow_day_count=360,
            )
            report.pop("rising")
            report["assumptions"].extend([
                "Borrow is available in the replay; historical CSCO availability, locates and rates are outside the SIP data",
                "Daily borrow is the largest modeled charge at any opening fill, rounded up to cents on whole borrow lots",
                "Short proceeds are restricted; only realized P&L from covers changes spendable cash",
                "Partial short entries cancel the remainder before pricing the cover for confirmed shares",
                "Locate fees, inventory recalls, broker intraday margin calls and short-sale price restrictions are outside the model",
            ])
            for name, rate in rates.items():
                report["scenarios"][name]["borrow_apr"] = rate
        else:
            report["assumptions"].extend([
                "Confirmed simulated sale proceeds are reusable; settlement is tracked in the account ledger",
                "A partial buy requests cancellation of its remainder before placing a target for the confirmed lot",
            ])
        if args.range_filter:
            report["range_filter"] = dict(lookback_seconds=RANGE_SECONDS, minimum_width_usd=MIN_RANGE,
                                          maximum_net_move_fraction=MAX_RANGE_DISPLACEMENT)
        if args.lot_stop:
            report["lot_stop_per_share_usd"] = STEP
        with ProcessPoolExecutor(max_workers=args.replay_workers) as pool:
            results = map(run_window, tasks) if args.replay_workers == 1 else pool.map(run_window, tasks)
            for scenario, window, result in results:
                if args.short:
                    result["borrow_cost"] = sum((d["borrow_cost"] for d in result["days"]), ZERO)
                    result["trading_fees"] = result["fees"] - result["borrow_cost"]
                report["scenarios"][scenario]["windows"][window] = result
                print_window(scenario, window, result)
                if args.short:
                    print(f"{scenario}/{window}: modeled borrow cost {result['borrow_cost']:.2f} USD", flush=True)
        args.output.parent.mkdir(parents=True, exist_ok=True)
        with args.output.open("x") as output:
            json.dump(report, output, default=str, indent=2)
            output.write("\n")
    except (OSError, KeyError, ValueError) as error:
        sys.exit(str(error))


if __name__ == "__main__":
    main()
