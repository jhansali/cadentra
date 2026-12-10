"""Deterministic, quote-driven backtest for the S0 fixed-target momentum baseline."""

from collections import Counter, defaultdict, deque
from collections.abc import Iterable
from dataclasses import asdict, dataclass
from datetime import date, datetime, timezone
from decimal import Decimal, ROUND_CEILING, ROUND_FLOOR
import re


D = Decimal
ZERO = D(0)
CENT = D("0.01")
FRACTIONAL_SHARE_STEP = D("0.000000001")
ShareQuantity = int | Decimal
BPS = D(10_000)
NS = 1_000_000_000
SECOND = NS
FLATTEN_SECONDS_BEFORE_CLOSE = 600
DEFAULT_REBOUND_SCAN_MINUTES = 30
STAMP = re.compile(r"(\d{4}-\d\d-\d\dT\d\d:\d\d:\d\d)(?:\.(\d{1,9}))?(Z|[+-]\d\d:\d\d)")
EPOCH = datetime(1970, 1, 1, tzinfo=timezone.utc)


def timestamp_ns(raw: str) -> int:
    match = STAMP.fullmatch(raw)
    if match is None:
        raise ValueError(f"Expected timezone-aware RFC 3339 timestamp: {raw}")
    whole, fraction, offset = match.groups()
    delta = datetime.fromisoformat(whole + offset) - EPOCH
    return (delta.days * 86_400 + delta.seconds) * NS + int((fraction or "").ljust(9, "0"))


@dataclass(frozen=True, slots=True)
class FeeSchedule:
    sec_sell_rate: Decimal
    taf_per_sell_share: Decimal
    cat_per_share: Decimal

    def charge(self, sell_notional: Decimal, shares_sold: ShareQuantity, shares_total: ShareQuantity) -> Decimal:
        components = (sell_notional * self.sec_sell_rate, shares_sold * self.taf_per_sell_share,
                      shares_total * self.cat_per_share)
        return sum((value.quantize(CENT, rounding=ROUND_CEILING) for value in components), ZERO)


@dataclass(frozen=True, slots=True)
class Policy:
    initial_cash: Decimal = D("3000")
    invested_limit: Decimal = D("0.90")
    subsector_limit: Decimal = D("0.40")
    max_positions: int = 10
    momentum_seconds: int = 60
    momentum_bps: Decimal = D("5")
    max_spread_bps: Decimal = D("3")
    min_price: Decimal = D("10")
    min_displayed_shares: int = 10
    take_profit: Decimal = D("0.0010")
    stop_loss: Decimal = D("0.0005")
    time_limit_seconds: int = 300
    daily_loss: Decimal = D("0.005")
    drawdown_limit: Decimal = D("0.05")
    latency_ms: int = 250
    quote_age_seconds: int = 5
    order_ttl_seconds: int = 5
    slippage_bps: Decimal = D("1")
    participation: Decimal = D("0.10")
    entry_limit_bps: Decimal = D("3")
    exit_limit_bps: Decimal = D("10")
    entry_notional: Decimal | None = None
    rebound_max_entry_attempts: int = 1
    rebound_scan_minutes: int = DEFAULT_REBOUND_SCAN_MINUTES
    reuse_sale_proceeds: bool = False
    size_entry_to_budget: bool = False
    stop_loss_per_share: Decimal | None = None


@dataclass(frozen=True, slots=True)
class Quote:
    symbol: str
    event_ns: int
    available_ns: int
    bid: Decimal
    ask: Decimal
    bid_size: int
    ask_size: int

    @property
    def midpoint(self) -> Decimal:
        return (self.bid + self.ask) / 2

    @property
    def valid(self) -> bool:
        return (self.bid.is_finite() and self.ask.is_finite() and ZERO < self.bid <= self.ask and
                self.bid_size > 0 and self.ask_size > 0 and self.available_ns >= self.event_ns)


def momentum_band(momentum_bps: Decimal) -> str:
    if momentum_bps < 10:
        return "below_10"
    if momentum_bps < 20:
        return "10_to_below_20"
    return "20_or_more"


def slipped_price(price: Decimal, direction: int, slippage_bps: Decimal) -> Decimal:
    return (price * (1 + direction * slippage_bps / BPS)).quantize(
        D("0.0001"), rounding=ROUND_CEILING if direction == 1 else ROUND_FLOOR)


@dataclass(frozen=True, slots=True)
class EntryForecast:
    gross_move_bps: Decimal
    execution_cost_bps: Decimal


def round_trip_cost(quote: Quote, policy: Policy, fees: FeeSchedule, execution_floor_bps: Decimal = ZERO,
                    *, quantity: ShareQuantity = 1) -> Decimal:
    buy_price = slipped_price(quote.ask, 1, policy.slippage_bps)
    sell_price = slipped_price(quote.bid, -1, policy.slippage_bps)
    execution_cost = max(buy_price - sell_price, quote.midpoint * execution_floor_bps / BPS)
    # Treat one round trip as the day's only activity for an entry-time fee estimate.
    # The ledger still books actual fees at the daily account level.
    return execution_cost * quantity + fees.charge(sell_price * quantity, quantity, 2 * quantity)


@dataclass(frozen=True, slots=True)
class Session:
    day: date
    open_ns: int
    close_ns: int
    settles: date
    universe: frozenset[str]


@dataclass(slots=True)
class Order:
    id: int
    symbol: str
    side: str
    reason: str
    quantity: ShareQuantity
    limit: Decimal
    arrival_ns: int
    expiry_ns: int
    remaining: ShareQuantity
    status: str = "pending"


@dataclass(slots=True)
class Position:
    started: int
    quantity: ShareQuantity = 0
    entry_value: Decimal = ZERO
    sold_value: Decimal = ZERO
    bought_shares: ShareQuantity = 0
    exit_trigger: str | None = None

    @property
    def entry_vwap(self) -> Decimal:
        return self.entry_value / self.bought_shares


@dataclass(slots=True)
class Display:
    price: Decimal
    size: int
    used: ShareQuantity = 0


class Replay:
    def __init__(self, policy: Policy, fees: FeeSchedule, subsectors: dict[str, str]):
        self.policy = policy
        self.fees = fees
        self.subsectors = subsectors
        self.cash = policy.initial_cash
        self.unsettled: dict[date, Decimal] = defaultdict(Decimal)
        self.positions: dict[str, Position] = {}
        self.pending: dict[str, Order] = {}
        self.orders: list[Order] = []
        self.fills: list[dict] = []
        self.days: list[dict] = []
        self.round_trip_pnl: list[Decimal] = []
        self.paid_fees = ZERO
        self.peak = self.cash
        self.max_drawdown = ZERO
        self.drawdown_halted = False
        self.benchmark_open: Decimal | None = None
        self.benchmark_close: Decimal | None = None
        self.entry_forecast: dict[str, EntryForecast] | None = None
        self.entry_momentum: dict[int, Decimal] | None = None
        self.cost_gate_counts: Counter[str] = Counter()
        self.cost_gate_entries: list[dict] = []

    def session(self, session: Session, quotes: Iterable[Quote]) -> None:
        self.current = session
        for day in sorted(tuple(self.unsettled)):
            if day <= session.day:
                self.cash += self.unsettled.pop(day)
        self.last: dict[str, Quote] = {}
        self.history: dict[str, deque[Quote]] = defaultdict(deque)
        self.display: dict[tuple[str, str], Display] = {}
        self.sell_notional = ZERO
        self.shares_sold = self.shares_total = 0
        self.daily_halted = False
        self.start_equity = self.cash + sum(self.unsettled.values(), ZERO)
        fill_count = len(self.fills)
        quote_count = 0
        closing_time = session.close_ns
        for quote in quotes:
            if not session.open_ns <= quote.event_ns <= quote.available_ns < closing_time:
                continue
            if not quote.valid:
                if quote.symbol in self.last and quote.event_ns >= self.last[quote.symbol].event_ns:
                    self.invalidate_quote(quote)
                continue
            if quote.symbol in self.last and quote.event_ns <= self.last[quote.symbol].event_ns:
                continue
            if quote.available_ns - quote.event_ns > self.policy.quote_age_seconds * SECOND:
                continue
            if quote.symbol == "QQQ":
                if self.benchmark_open is None:
                    self.benchmark_open = quote.midpoint
                self.benchmark_close = quote.midpoint
                continue
            if quote.symbol not in session.universe:
                continue
            quote_count += 1
            self.last[quote.symbol] = quote
            self.update_display(quote)
            if self.positions:
                self.update_halts()
            self.process(quote)
        for order in self.pending.values():
            order.status = "expired"
        self.pending.clear()
        daily_fees = self.current_fees()
        self.paid_fees += daily_fees
        # Fees due after a sale can be withheld from those proceeds. Spendable cash
        # still reserves these costs intraday before eligibility is evaluated.
        sale_cash = min(self.unsettled.get(session.settles, ZERO), daily_fees)
        if sale_cash:
            self.unsettled[session.settles] -= sale_cash
        self.spend_cash(daily_fees - sale_cash)
        self.days.append(dict(date=session.day.isoformat(), quotes=quote_count,
                              fills=len(self.fills) - fill_count, fees=daily_fees,
                              net_equity=self.equity(include_current_fees=False),
                              settled_cash=self.cash, halt=self.daily_halted or self.drawdown_halted,
                              open_positions={symbol: p.quantity for symbol, p in self.positions.items()}))
        if self.policy.reuse_sale_proceeds:
            self.days[-1].update(reusable_cash=self.available_cash(), unsettled_sale_proceeds=sum(self.unsettled.values(), ZERO))

    def invalidate_quote(self, quote: Quote) -> None:
        self.last.pop(quote.symbol)
        self.history[quote.symbol].clear()
        self.display.pop((quote.symbol, "buy"), None)
        self.display.pop((quote.symbol, "sell"), None)
        if quote.symbol in self.pending:
            self.pending.pop(quote.symbol).status = "invalid_quote"

    def current_fees(self) -> Decimal:
        return self.fees.charge(self.sell_notional, self.shares_sold, self.shares_total)

    def available_cash(self) -> Decimal:
        return self.cash + sum(self.unsettled.values(), ZERO) if self.policy.reuse_sale_proceeds else self.cash

    def spend_cash(self, amount: Decimal) -> None:
        if not self.policy.reuse_sale_proceeds or amount <= self.cash:
            self.cash -= amount
            return
        if amount > self.available_cash():
            raise AssertionError("Payment exceeds available cash")
        remaining = amount - self.cash
        self.cash = ZERO
        for settlement_day in sorted(self.unsettled):
            debit = min(remaining, self.unsettled[settlement_day])
            self.unsettled[settlement_day] -= debit
            remaining -= debit
            if not remaining:
                break

    def market_value(self, symbol: str, position: Position) -> Decimal:
        last = self.last.get(symbol)
        return position.quantity * (last.bid if last else position.entry_vwap)

    def equity(self, *, include_current_fees: bool = True) -> Decimal:
        holdings = sum((self.market_value(s, p) for s, p in self.positions.items()), ZERO)
        fees = self.current_fees() if include_current_fees else ZERO
        return self.cash + sum(self.unsettled.values(), ZERO) + holdings - fees

    def update_halts(self) -> None:
        equity = self.equity()
        self.peak = max(self.peak, equity)
        drawdown = (self.peak - equity) / self.peak
        self.max_drawdown = max(drawdown, self.max_drawdown)
        self.drawdown_halted |= drawdown >= self.policy.drawdown_limit
        self.daily_halted |= equity <= self.start_equity * (1 - self.policy.daily_loss)
        if self.daily_halted or self.drawdown_halted:
            self.cancel_halted_buys()

    def cancel_halted_buys(self) -> None:
        for key, order in tuple(self.pending.items()):
            if order.side == "buy":
                self.pending.pop(key).status = "risk_halt"

    def update_display(self, quote: Quote) -> None:
        for side, price, size in (("buy", quote.ask, quote.ask_size), ("sell", quote.bid, quote.bid_size)):
            key = (quote.symbol, side)
            previous = self.display.get(key)
            if previous is None or previous.price != price:
                self.display[key] = Display(price, size)
            else:
                previous.size = size

    def process(self, quote: Quote) -> None:
        signal_history = self.history[quote.symbol]
        signal_history.append(quote)
        cutoff = quote.available_ns - self.policy.momentum_seconds * SECOND
        while len(signal_history) > 1 and signal_history[1].available_ns <= cutoff:
            signal_history.popleft()
        if self.manage_position(quote):
            return
        if quote.available_ns >= self.current.close_ns - 900 * SECOND or self.daily_halted or self.drawdown_halted:
            return
        anchor = signal_history[0]
        if not cutoff - self.policy.quote_age_seconds * SECOND <= anchor.available_ns <= cutoff:
            return
        momentum = (quote.midpoint / anchor.midpoint - 1) * BPS
        if momentum >= self.policy.momentum_bps and self.entry_quote_eligible(quote):
            self.submit(quote, "buy", 0, "momentum", momentum_bps=momentum)

    def entry_quote_eligible(self, quote: Quote) -> bool:
        spread = (quote.ask - quote.bid) / quote.midpoint * BPS
        return (spread <= self.policy.max_spread_bps and quote.bid >= self.policy.min_price
                and min(quote.bid_size, quote.ask_size) >= self.policy.min_displayed_shares)

    def manage_position(self, quote: Quote) -> bool:
        """Advance orders and positions. A managed symbol cannot enter again on this quote."""
        latest_entry = self.current.close_ns - 900 * SECOND
        for symbol, order in tuple(self.pending.items()):
            if order.expiry_ns <= quote.available_ns or (order.side == "buy" and quote.available_ns >= latest_entry):
                self.pending.pop(symbol).status = "expired"
        position = self.positions.get(quote.symbol)
        if position is not None and position.exit_trigger is None:
            position.exit_trigger = self.exit_reason(quote, position)
        reason = position.exit_trigger if position else None
        if reason and quote.symbol in self.pending and self.pending[quote.symbol].side == "buy":
            self.pending.pop(quote.symbol).status = "exit_required"
        order = self.pending.get(quote.symbol)
        if order:
            self.fill(order, quote)
            return True
        if position:
            if reason:
                self.submit(quote, "sell", position.quantity, reason)
            return True
        return False

    def exit_reason(self, quote: Quote, position: Position) -> str | None:
        if quote.available_ns >= self.current.close_ns - FLATTEN_SECONDS_BEFORE_CLOSE * SECOND:
            return "session_close"
        if self.daily_halted or self.drawdown_halted:
            return "risk_halt"
        entry = position.entry_vwap
        change = quote.bid / entry - 1
        if change >= self.policy.take_profit:
            return "take_profit"
        stop_offset = self.policy.stop_loss_per_share
        hit_stop = change <= -self.policy.stop_loss if stop_offset is None else quote.bid <= entry - stop_offset
        if hit_stop:
            return "stop_loss"
        if quote.available_ns - position.started >= self.policy.time_limit_seconds * SECOND:
            return "time_limit"
        return None

    def submit(self, quote: Quote, side: str, quantity: ShareQuantity, reason: str,
               *, momentum_bps: Decimal | None = None, decision_ns: int | None = None,
               sell_limit_price: Decimal | None = None, sell_expiry_ns: int | None = None) -> str:
        if side == "buy":
            limit = (quote.ask * (1 + self.policy.entry_limit_bps / BPS)).quantize(CENT, rounding=ROUND_CEILING)
            quantity = self.buy_quantity(quote.symbol, limit)
        else:
            limit = sell_limit_price
            if limit is None:
                limit = (quote.bid * (1 - self.policy.exit_limit_bps / BPS)).quantize(CENT, rounding=ROUND_FLOOR)
            quantity = min(quantity, self.positions[quote.symbol].quantity)
        if quantity <= 0 or limit <= ZERO:
            return "risk_budget"
        decided = quote.available_ns if decision_ns is None else decision_ns
        arrival = decided + self.policy.latency_ms * 1_000_000
        deadline = sell_expiry_ns if sell_expiry_ns is not None else arrival + self.policy.order_ttl_seconds * SECOND
        expiry = min(deadline, self.current.close_ns)
        if decided < quote.available_ns or arrival >= expiry:
            return "invalid_decision_time"
        order_id = len(self.orders) + 1
        if side == "buy" and self.entry_forecast is not None:
            forecast = self.entry_forecast.get("all")
            if forecast is None and momentum_bps is not None:
                forecast = self.entry_forecast.get(momentum_band(momentum_bps))
            if forecast is None:
                self.cost_gate_counts["missing_estimate"] += 1
                return "missing_estimate"
            expected_gain = quote.midpoint * forecast.gross_move_bps / BPS * quantity
            estimate = round_trip_cost(quote, self.policy, self.fees, forecast.execution_cost_bps, quantity=quantity)
            if expected_gain <= estimate:
                self.cost_gate_counts["below_cost"] += 1
                return "below_cost"
            self.cost_gate_counts["passed"] += 1
            self.cost_gate_entries.append(dict(order_id=order_id, expected_gain=expected_gain, estimated_cost=estimate))
        order = Order(order_id, quote.symbol, side, reason, quantity, limit, arrival, expiry, quantity)
        if side == "buy" and self.entry_momentum is not None and momentum_bps is not None:
            self.entry_momentum[order_id] = momentum_bps
        self.pending[quote.symbol] = order
        self.orders.append(order)
        return "submitted"

    def buy_quantity(self, symbol: str, limit: Decimal) -> ShareQuantity:
        if limit <= ZERO:
            return 0
        notional = self.policy.entry_notional
        quantity = 1 if notional is None else (notional / limit).quantize(FRACTIONAL_SHARE_STEP, rounding=ROUND_FLOOR)
        pending = [(s, order) for s, order in self.pending.items() if order.side == "buy"]
        if len(set(self.positions) | {s for s, _ in pending}) >= self.policy.max_positions:
            return 0
        holdings = [(s, self.market_value(s, p)) for s, p in self.positions.items()]
        reserved = [(s, order.limit * order.remaining) for s, order in pending]
        exposure = holdings + reserved
        equity = self.equity()
        sector = self.subsectors.get(symbol, "unclassified")
        sector_used = sum((value for s, value in exposure if self.subsectors.get(s, "unclassified") == sector), ZERO)
        reserved_fees = sum((self.fees.charge(ZERO, 0, order.remaining) for _, order in pending), ZERO)
        cash = self.available_cash() - self.current_fees() - sum((value for _, value in reserved), ZERO) - reserved_fees
        exposure_budget = min(equity * self.policy.invested_limit - sum((value for _, value in exposure), ZERO),
                              equity * self.policy.subsector_limit - sector_used)
        if self.policy.size_entry_to_budget and notional is not None:
            upper = min(quantity, max(ZERO, min(exposure_budget, cash)) / limit)
            budget = min(notional, exposure_budget, cash - self.fees.charge(ZERO, 0, upper))
            return (max(ZERO, budget) / limit).quantize(FRACTIONAL_SHARE_STEP, rounding=ROUND_FLOOR)
        budget = min(exposure_budget, cash - self.fees.charge(ZERO, 0, quantity))
        return quantity if limit * quantity <= budget else 0

    def execution(self, order: Order, quote: Quote, *, whole_shares: bool = False) -> tuple[Decimal, ShareQuantity] | None:
        if quote.event_ns <= order.arrival_ns:
            return None
        display = self.display[(quote.symbol, order.side)]
        displayed_capacity = display.size * self.policy.participation
        if self.policy.entry_notional is not None and not whole_shares:
            capacity = displayed_capacity.quantize(FRACTIONAL_SHARE_STEP, rounding=ROUND_FLOOR)
        else:
            capacity = int(displayed_capacity)
        quantity = min(order.remaining, capacity - display.used)
        if quantity <= 0:
            return None
        direction = 1 if order.side == "buy" else -1
        price = slipped_price(display.price, direction, self.policy.slippage_bps)
        if (price - order.limit) * direction > ZERO:
            return None
        return price, quantity

    def fill(self, order: Order, quote: Quote, *, inventory_key: str | None = None) -> None:
        execution = self.execution(order, quote)
        if execution is None:
            return
        price, quantity = execution
        key = quote.symbol if inventory_key is None else inventory_key
        position = self.positions.get(key)
        value = price * quantity
        if order.side == "buy":
            if value + self.current_fees() + self.fees.charge(ZERO, 0, quantity) > self.available_cash():
                self.pending.pop(key).status = "cash_rejected"
                return
            self.spend_cash(value)
            if position is None:
                position = Position(quote.available_ns)
                self.positions[key] = position
            position.quantity += quantity
            position.bought_shares += quantity
            position.entry_value += value
        else:
            if position is None or position.quantity < quantity:
                raise AssertionError("Sell exceeds available inventory")
            position.quantity -= quantity
            position.sold_value += value
            self.unsettled[self.current.settles] += value
            self.sell_notional += value
            self.shares_sold += quantity
            if position.quantity == 0:
                self.round_trip_pnl.append(position.sold_value - position.entry_value)
                del self.positions[key]
        self.record_fill(key, order, quote, price, quantity)

    def record_fill(self, key: str, order: Order, quote: Quote, price: Decimal, quantity: ShareQuantity) -> None:
        display = self.display[(quote.symbol, order.side)]
        direction = 1 if order.side == "buy" else -1
        self.shares_total += quantity
        display.used += quantity
        order.remaining -= quantity
        if order.remaining == 0:
            self.pending.pop(key).status = "filled"
        self.fills.append(dict(order_id=order.id, symbol=order.symbol, side=order.side, reason=order.reason,
                               quantity=quantity, price=price, event_ns=quote.event_ns,
                               notional=price * quantity, spread_cost=direction * (display.price - quote.midpoint) * quantity,
                               slippage_cost=direction * (price - display.price) * quantity))
        self.update_halts()


def replay(sessions: Iterable[tuple[Session, Iterable[Quote]]], policy: Policy,
           fees: FeeSchedule, subsectors: dict[str, str] | None = None, *,
           entry_forecasts: dict[date, dict[str, EntryForecast]] | None = None,
           entry_momentum: dict[int, Decimal] | None = None,
           runner_type: type[Replay] = Replay, runner_options: dict | None = None) -> dict:
    runner = runner_type(policy, fees, subsectors or {}, **(runner_options or {}))
    runner.entry_momentum = entry_momentum
    count = 0
    for session, quotes in sessions:
        if entry_forecasts is not None:
            runner.entry_forecast = entry_forecasts.get(session.day, {})
        runner.session(session, quotes)
        count += 1
        if runner.positions:
            break
    if count == 0:
        raise ValueError("At least one session is required")
    equity = runner.days[-1]["net_equity"]
    net_pnl = equity - policy.initial_cash
    orders = [asdict(order) for order in runner.orders]
    fills = runner.fills
    spread = sum((fill["spread_cost"] for fill in fills), ZERO)
    slippage = sum((fill["slippage_cost"] for fill in fills), ZERO)
    benchmark = None
    if runner.benchmark_open is not None and runner.benchmark_close is not None:
        benchmark = runner.benchmark_close / runner.benchmark_open - 1
    result = dict(complete=not runner.positions, sessions=count, initial_equity=policy.initial_cash,
                  net_equity=equity, net_pnl=net_pnl, gross_fill_pnl=net_pnl + runner.paid_fees,
                  pnl_at_fill_midpoints=net_pnl + runner.paid_fees + spread + slippage,
                  net_return=net_pnl / policy.initial_cash, fees=runner.paid_fees, spread_cost=spread,
                  slippage_cost=slippage, execution_cost_vs_mid=spread + slippage,
                  max_drawdown=runner.max_drawdown, qqq_midpoint_return=benchmark, cash_return=ZERO,
                  round_trips=len(runner.round_trip_pnl), gross_winning_round_trips=sum(p > 0 for p in runner.round_trip_pnl),
                  average_net_per_round_trip=(net_pnl / len(runner.round_trip_pnl)
                                              if runner.round_trip_pnl and not runner.positions else None),
                  unknown_overnight_mark=bool(runner.positions), turnover=sum((f["notional"] for f in fills), ZERO),
                  unresolved_positions={s: p.quantity for s, p in runner.positions.items()},
                  days=runner.days, orders=orders, fills=fills)
    if entry_forecasts is not None:
        result["entry_cost_gate"] = dict(counts=dict(runner.cost_gate_counts), entries=runner.cost_gate_entries)
    return result
