"""Historical order, fill and portfolio events for the scalping research."""
from collections import Counter
from dataclasses import dataclass, field
from heapq import heappop, heappush
from itertools import count, groupby
from math import ceil, floor

import numpy as np

from .backtest import SECOND
from .research import SUBSECTORS
from .scalp_signals import candidate, fees

MS = SECOND // 1000


def book(tape, time, max_age=SECOND):
    quotes = tape.q
    index = int(quotes["ns"].searchsorted(time, side="right")) - 1
    if index >= 0 and quotes["valid"][index] and time - quotes["ns"][index] <= max_age:
        return index
    return None


def passive_fill(tape, side, limit, quantity, start, end, scenario, *, whole_shares=False):
    """Require a qualifying trade strictly through the limit and past the queue proxy."""
    quotes, trades = tape.q, tape.t
    i = book(tape, start)
    if i is None:
        return None
    if side == 1:
        best, depth = quotes["bid"][i], quotes["bs"][i]
    else:
        best, depth = quotes["ask"][i], quotes["az"][i]
    queue = depth * scenario.queue if side * (limit - best) <= 1e-8 else 0
    first, last = trades["ns"].searchsorted([start, end], side="right")
    times = trades["ns"][first:last]
    prices = trades["price"][first:last]
    sizes = trades["size"][first:last]
    qualifying = side * (prices - limit) < -1e-8
    indices = np.flatnonzero(qualifying)
    if not len(indices):
        return None
    # Top of book has no routing or venue queue information. A through print consumes
    # the assumed queue ahead; the simulated order receives a share of available size.
    quote_indices = quotes["ns"].searchsorted(times[indices], side="left") - 1
    prior = quote_indices.clip(min=0)
    known = ((quote_indices >= 0) & quotes["valid"][prior] &
             (times[indices] - quotes["ns"][prior] <= SECOND))
    indices = indices[known]
    cumulative = np.cumsum(sizes[indices]) - queue
    step = 1 if whole_shares or side == -1 else 1e-6
    for j in np.flatnonzero(cumulative * scenario.participation >= step):
        i = indices[j]
        allocated = min(sizes[i], cumulative[j]) * scenario.participation
        filled = min(quantity, floor(allocated / step + 1e-8) * step)
        if filled >= step:
            return int(times[i]), filled
    return None


@dataclass
class Order:
    id: int
    signal: object
    intent: dict
    submitted: int
    reserve: float
    log: dict
    borrow: float
    quantity: float = 0.0
    entered: int = 0
    remaining: float = 0.0
    sales: float = 0.0
    exit_value: float = 0.0
    exit_slippage: float = 0.0
    exit_spread: float = 0.0
    entry_spread: float = 0.0
    exit_reason: str = ""
    exit_quotes: set = field(default_factory=set)

    @property
    def limit(self):
        return self.intent["limit"]

    @property
    def side(self):
        return self.signal.side


class Replay:
    def __init__(self, day, config, scenario, *, capital=None):
        self.day = day
        self.config = config
        self.scenario = scenario
        self.capital = float(config["capital"] if capital is None else capital)
        self.close = len(day["QQQ"].f["mid"]) * SECOND
        self.pnl = self.peak_reserved = self.allocated = self.drawdown = 0.0
        self.high_water = self.capital
        self.occupancy = self.last_update = 0.0
        self.losses = 0
        self.halted = bool(config["kill"])
        self.log = []
        self.trades = []
        self.equity = []
        self.orders = {}
        self.rejects = Counter()
        self.recent_rejects = []
        self.events = []
        self.sequence = count()
        self.seen = set()

    def schedule(self, time, event, order, value=None):
        if time < self.close:
            heappush(self.events, (time, next(self.sequence), event, order, value))

    def mark(self, time):
        result = self.capital + self.pnl
        reserved = 0.0
        for symbol, order in self.orders.items():
            reserved += order.reserve
            if not order.quantity:
                continue
            tape = self.day[symbol]
            i = book(tape, time)
            side = "bid" if order.side == 1 else "ask"
            price = float(tape.q[side][i]) if i is not None else order.limit
            value = order.exit_value + order.remaining * price
            result += order.side * (value - order.quantity * order.limit) - order.borrow
        self.occupancy += (time - self.last_update) * reserved
        self.last_update = time
        self.high_water = max(self.high_water, result)
        self.drawdown = max(self.drawdown, self.high_water - result)
        self.equity.append([int(time), round(result, 8), round(reserved, 8)])
        if (result - self.capital <= -self.config["max_daily_loss"] or
                self.drawdown >= self.config["max_drawdown"] or self.losses >= self.config["loss_streak"] or
                len(self.recent_rejects) >= self.config["rejects_per_min"]):
            if not self.halted:
                for order in self.orders.values():
                    if not order.quantity:
                        order.log["cancel_sent"] = int(time)
                        order.log["cancel_reason"] = "risk_halt"
                        self.schedule(time + self.scenario.latency_ms * MS, "cancel", order)
            self.halted = True
        return result

    def pretrade(self, signal, intent, time):
        cfg = self.config
        symbol, side = signal.symbol, signal.side
        book_features = self.day[symbol].f
        i = signal.second
        if (self.halted or (cfg["direction"] and side != cfg["direction"]) or
                len(self.trades) + len(self.orders) >= cfg["day_trade_limit"]):
            return "disabled_or_halted", 0, 0
        if time >= self.close - 60 * SECOND or symbol in self.orders or len(self.orders) >= cfg["max_positions"]:
            return "slot_unavailable", 0, 0
        if (book_features["age"][i] + self.scenario.feed_ms > cfg["max_age_ms"] or
                self.scenario.slip > cfg["max_slip_bps"] or book_features["bps"][i] > cfg["max_spread_bps"]
                or book_features["vol"][i] > cfg["max_vol_bps"]):
            return "market_data_limits", 0, 0
        amount = intent["quantity"] * intent["limit"]
        buffer = 1
        borrow = 0
        if side == -1:
            if (cfg["short_mode"] != "hypothetical_etb" or self.capital + self.pnl < 2000 or
                    symbol in cfg["short_exclusions"] or cfg["short_restrictions"].get(symbol, False)):
                return "short_restricted", 0, 0
            buffer = 1.03
            rate = max(self.scenario.borrow_floor, cfg["borrow_apr"])
            borrow = ceil(100 * ceil(intent["quantity"] / 100) * intent["limit"] * rate / 360 * 100) / 100
        reserved = amount * buffer + fees(intent["limit"], intent["quantity"], self.scenario) + borrow
        gross = sum(o.reserve for o in self.orders.values())
        net = sum(o.side * o.reserve for o in self.orders.values())
        sector = sum(o.reserve for s, o in self.orders.items() if SUBSECTORS[s] == SUBSECTORS[symbol])
        unavailable = self.allocated if not cfg["reuse"] else gross
        if (amount > cfg["symbol_limit"] + 1e-7 or gross + reserved > cfg["gross"] or
                abs(net + side * reserved) > cfg["net"] or sector + reserved > cfg["sector"] or
                unavailable + reserved > self.capital + min(0, self.pnl)):
            return "exposure_or_cash", 0, 0
        return "", reserved, borrow

    def submit(self, signal, intent, time):
        reason, reserved, borrow = self.pretrade(signal, intent, time)
        if reason:
            self.rejects[reason] += 1
            return
        arrival = time + self.scenario.latency_ms * MS
        expiry = min(arrival + self.config["timeout"] * SECOND, self.close - 60 * SECOND)
        tape = self.day[signal.symbol]
        record = dict(id=len(self.log) + 1, symbol=signal.symbol, strategy=signal.strategy,
                      side=signal.side, event="entry", time=int(time), arrival=int(arrival),
                      request_cancel=int(expiry), limit=intent["limit"], requested=intent["quantity"],
                      status="pending", regime=signal.regime, forecast=intent["forecast"])
        self.log.append(record)
        order = Order(record["id"], signal, intent, time, reserved, record, borrow)
        self.orders[signal.symbol] = order
        if not self.config["reuse"]:
            self.allocated += reserved
        self.peak_reserved = max(self.peak_reserved, sum(o.reserve for o in self.orders.values()))
        self.schedule(arrival, "ack", order)
        self.schedule(expiry, "cancel_request", order)
        # A conservative maker-only model rejects an entry that becomes marketable
        # during routing. Tick execution remains distinct from the decision clock.
        i = book(tape, arrival, self.config["max_age_ms"] * MS)
        opposing = "ask" if signal.side == 1 else "bid"
        if i is None or signal.side * (intent["limit"] - tape.q[opposing][i]) >= -1e-8:
            self.schedule(arrival, "reject", order)
            return
        fill = passive_fill(tape, signal.side, intent["limit"], intent["quantity"], arrival,
                            expiry + self.scenario.latency_ms * MS, self.scenario)
        if fill is not None:
            self.schedule(fill[0], "fill", order, fill[1])
        self.schedule(expiry + self.scenario.latency_ms * MS, "cancel", order)

    def exit_trigger(self, order):
        tape = self.day[order.signal.symbol]
        quotes = tape.q
        timeout = min(order.entered + self.config["hold"] * SECOND, self.close - 45 * SECOND)
        first, last = quotes["ns"].searchsorted([order.entered, timeout], side="right")
        side = "bid" if order.side == 1 else "ask"
        pnl_bps = order.side * (quotes[side][first:last] / order.limit - 1) * 1e4
        target = pnl_bps >= order.intent["target"]
        stop = pnl_bps <= -order.intent["stop"]
        hits = np.flatnonzero(quotes["valid"][first:last] & (target | stop))
        trigger, reason = timeout, "end_of_day" if timeout == self.close - 45 * SECOND else "timeout"
        if len(hits):
            k = hits[0]
            trigger = int(quotes["ns"][first + k]) + self.scenario.feed_ms * MS
            reason = "target" if target[k] else "stop"
        start = order.entered // SECOND + 1
        finish = min(len(tape.f["r5"]), trigger // SECOND + 1)
        adverse = ((order.side * tape.f["flow"][start:finish] < -.35) &
                   (order.side * tape.f["r5"][start:finish] < -3))
        market = order.side * self.day["QQQ"].f["r5"][start:finish] < -12
        bad = np.flatnonzero(adverse | market)
        if len(bad):
            invalidation = int(start + bad[0]) * SECOND + self.scenario.feed_ms * MS
            if invalidation < trigger:
                trigger, reason = invalidation, "adverse_market" if market[bad[0]] else "signal_invalidated"
        return trigger, reason

    def exit(self, order, time, record):
        if not (order.remaining > 0 and self.orders.get(order.signal.symbol) is order):
            return
        tape = self.day[order.signal.symbol]
        quotes = tape.q
        idx = book(tape, time, self.config["max_age_ms"] * MS)
        if idx is not None and idx not in order.exit_quotes:
            order.exit_quotes.add(idx)
            side, depth = ("bid", "bs") if order.side == 1 else ("ask", "az")
            size = min(order.remaining, float(quotes[depth][idx]) * self.scenario.participation)
            if order.side == -1:
                size = floor(size + 1e-8)
            raw = float(quotes[side][idx])
            slip = raw * self.scenario.slip / 1e4
            price = raw - order.side * slip
            if size > 0:
                order.remaining = max(0, order.remaining - size)
                order.exit_value += size * price
                order.exit_slippage += size * slip
                order.exit_spread += size * (quotes["ask"][idx] - quotes["bid"][idx]) / 2
                record["fills"].append(dict(time=int(time), quantity=size, price=price))
        if order.remaining > 1e-8:
            self.schedule(time + 250 * MS, "exit", order, record)
            return
        record["status"] = "filled"
        qty = order.quantity
        entry_value = order.limit * qty
        gross = order.side * (order.exit_value - entry_value)
        sale = (order.exit_value if order.side == 1 else entry_value) / qty
        fee = fees(sale, qty, self.scenario)
        net = gross - fee - order.borrow
        if not self.config["reuse"]:
            self.allocated += entry_value + fee + order.borrow - order.reserve
        self.pnl += net
        self.losses = self.losses + 1 if net < 0 else 0
        self.trades.append(dict(symbol=order.signal.symbol, strategy=order.signal.strategy,
                                side=order.side, regime=order.signal.regime, entry=order.entered,
                                exit=time, quantity=qty, entry_price=order.limit,
                                exit_price=order.exit_value / qty, gross=gross, net=net, fees=fee,
                                borrow=order.borrow, slippage=order.exit_slippage,
                                spread=order.entry_spread + order.exit_spread,
                                turnover=entry_value + order.exit_value, reason=order.exit_reason,
                                hold=(time - order.entered) / SECOND))
        del self.orders[order.signal.symbol]

    def advance(self, until):
        while self.events and self.events[0][0] <= until:
            time, _, event, order, value = heappop(self.events)
            if self.orders.get(order.signal.symbol) is not order:
                continue
            self.mark(time)
            if event == "ack":
                order.log["ack"] = int(time)
                order.log["status"] = "resting"
            if event == "cancel_request" and not order.quantity:
                order.log["cancel_sent"] = int(time)
                order.log["status"] = "pending_cancel"
            if event in ("cancel", "reject") and not order.quantity:
                order.log["status"] = "cancelled" if event == "cancel" else "rejected"
                order.log["finished"] = int(time)
                if not self.config["reuse"]:
                    self.allocated -= order.reserve
                if event == "reject":
                    self.recent_rejects = [t for t in self.recent_rejects if t >= time - 60 * SECOND]
                    self.recent_rejects.append(time)
                del self.orders[order.signal.symbol]
            if event == "fill":
                order.log.update(status="filled" if value == order.intent["quantity"] else "partial_cancel",
                                 quantity=value, fill_time=int(time), fill_price=order.limit)
                order.entered = int(time)
                order.quantity = order.remaining = value
                tape = self.day[order.signal.symbol]
                i = book(tape, time)
                mid = ((tape.q["bid"][i] + tape.q["ask"][i]) / 2 if i is not None else order.limit)
                order.entry_spread = order.side * (order.limit - mid) * value
                trigger, reason = self.exit_trigger(order)
                order.exit_reason = reason
                self.schedule(trigger, "exit_submit", order)
            if event == "exit_submit":
                if order.quantity <= 0 or order.side not in (-1, 1) or not 0 < order.remaining <= order.quantity:
                    raise ValueError("Exit would exceed reconciled inventory")
                arrival = time + self.scenario.latency_ms * MS
                record = dict(id=len(self.log) + 1, parent=order.id, symbol=order.signal.symbol,
                              strategy=order.signal.strategy, side=-order.side, event="exit",
                              time=int(time), arrival=int(arrival), requested=order.remaining,
                              status="working", reason=order.exit_reason, fills=[])
                self.log.append(record)
                self.schedule(arrival, "exit", order, record)
            if event == "exit":
                self.exit(order, time, value)
            self.mark(time)

    def run(self, signals):
        for second, group in groupby(signals, key=lambda s: s.second):
            time = second * SECOND + self.scenario.feed_ms * MS
            self.advance(time)
            self.mark(time)
            selected = []
            for signal in group:
                if signal in self.seen:
                    continue
                self.seen.add(signal)
                if self.config["regime_filter"] and signal.regime not in self.config["regime_allow"][signal.strategy]:
                    continue
                if signal.strategy not in self.config["strategies"] or (self.config["direction"] and
                        signal.side != self.config["direction"]):
                    continue
                intent = candidate(signal, self.day[signal.symbol].f, self.config, self.scenario)
                if intent:
                    selected.append((signal, intent))
                else:
                    self.rejects["insufficient_edge_or_size"] += 1
            for signal, intent in sorted(selected, key=lambda x: (-x[1]["score"], x[0].symbol, x[0].strategy)):
                self.submit(signal, intent, time)
                self.advance(time)
        self.advance(self.close - 1)
        ending_equity = self.mark(self.close - 1)
        open_symbols = list(self.orders)
        return dict(complete=not open_symbols, open_symbols=open_symbols, start=self.capital, end=ending_equity,
                    realized=self.pnl, unrealized=ending_equity - self.capital - self.pnl, orders=self.log,
                    trades=self.trades, equity=self.equity, peak_reserved=self.peak_reserved,
                    utilization=self.occupancy / ((self.close - 1) * self.capital), drawdown=self.drawdown,
                    rejected=self.rejects, halted=self.halted)
