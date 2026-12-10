"""Replay paired passive quotes on the same trades and costs as the scalping study."""

import argparse
from collections import Counter
from dataclasses import dataclass, field
from heapq import heappop, heappush
from itertools import count
import json
from math import ceil, floor
from pathlib import Path

from .alpaca_history import file_digest
from .backtest import SECOND
from .research import SUBSECTORS
from .scalp_data import ROOT, save
from .scalp_features import load_day
from .scalp_replay import MS, Replay, book, passive_fill
from .scalp_signals import CASES, fees, signals
from .scalp_study import summary, validate_config


@dataclass
class Pair:
    symbol: str
    quantity: int
    bid: float
    ask: float
    buy_reserve: float
    sell_reserve: float
    borrow: float
    legs: dict
    cancel_deadline: int
    fills: dict = field(default_factory=dict)
    hedges: list = field(default_factory=list)
    used_quotes: set = field(default_factory=set)
    borrow_due: bool = False
    unwind_started: bool = False
    extended: bool = False

    @property
    def inventory(self):
        return sum(side * fill[1] for side, fill in self.fills.items()) + sum(
            fill["side"] * fill["qty"] for fill in self.hedges
        )


class MarketMaker:
    def __init__(self, day, config, scenario, capital, *, opposite_wait_seconds=0):
        self.day, self.config, self.scenario = day, config, scenario
        self.capital = capital
        self.delay = scenario.latency_ms * MS
        self.opposite_wait = opposite_wait_seconds * SECOND
        self.end = len(day["QQQ"].f["mid"]) * SECOND
        self.live = {}
        self.events = []
        self.sequence = count()
        self.orders, self.trades, self.equity = [], [], []
        self.pnl = self.drawdown = self.peak_reserved = 0.0
        self.high_water = capital
        self.losses = 0
        self.halted = config["kill"]
        self.rejections = []
        self.denied = Counter()

    def event(self, time, name, pair, data=None):
        if time < self.end:
            heappush(self.events, (int(time), next(self.sequence), name, pair, data))

    def quote(self, symbol, second):
        cfg = self.config
        f = self.day[symbol].f
        if (not f["ready"][second] or f["age"][second] + self.scenario.feed_ms > cfg["max_age_ms"]
                or not 0 < f["bps"][second] <= cfg["max_spread_bps"]
                or f["vol"][second] > cfg["max_vol_bps"]):
            return None
        bid = floor(float(f["bid"][second]) * 100 + 1e-8) / 100
        ask = ceil(float(f["ask"][second]) * 100 - 1e-8) / 100
        quantity = floor(min(cfg["size"], cfg["symbol_limit"]) / ask)
        if quantity <= 0:
            return None
        rate = max(cfg["borrow_apr"], self.scenario.borrow_floor)
        borrow = ceil(ceil(quantity / 100) * 100 * ask * rate / 360 * 100) / 100
        charges = fees(ask, quantity, self.scenario)
        edge = quantity * (ask - bid) - charges - borrow
        if edge <= 1e-9:
            return None
        return edge, bid, ask, quantity, charges, borrow

    def post(self, symbol, quote, time):
        cfg = self.config
        _, bid, ask, qty, charges, borrow = quote
        buy, sell = bid * qty + charges, ask * qty * 1.03 + charges + borrow
        # Reserve both legs independently, including a sell-first short.
        buy_total = sum(pair.buy_reserve for pair in self.live.values()) + buy
        sell_total = sum(pair.sell_reserve for pair in self.live.values()) + sell
        sector = sum(pair.buy_reserve + pair.sell_reserve for s, pair in self.live.items()
                     if SUBSECTORS[s] == SUBSECTORS[symbol])
        if (self.halted or cfg["short_mode"] != "hypothetical_etb"
                or self.capital + self.pnl < 2000 or symbol in cfg["short_exclusions"]
                or cfg["short_restrictions"].get(symbol, False) or not cfg["reuse"]
                or self.scenario.slip > cfg["max_slip_bps"]
                or len(self.trades) + len(self.live) >= cfg["day_trade_limit"]):
            self.denied["risk_or_short_restricted"] += 1
            return
        if (symbol in self.live or len(self.live) >= cfg["max_positions"]
                or buy_total + sell_total > min(cfg["gross"], self.capital + min(0, self.pnl))
                or max(buy_total, sell_total) > cfg["net"] or sector + buy + sell > cfg["sector"]):
            self.denied["exposure_or_slot"] += 1
            return
        arrival = time + self.delay
        expiry = arrival + cfg["timeout"] * SECOND
        legs = {}
        for side, limit in [(1, bid), (-1, ask)]:
            record = dict(id=len(self.orders) + 1, symbol=symbol, event="entry", side=side, requested=qty,
                          limit=limit, time=time, arrival=arrival, request_cancel=expiry, status="pending")
            self.orders.append(record)
            legs[side] = record
        pair = Pair(symbol, qty, bid, ask, buy, sell, borrow, legs, expiry)
        self.live[symbol] = pair
        self.peak_reserved = max(self.peak_reserved, buy_total + sell_total)
        self.event(arrival, "arrive", pair, expiry)
        self.set_deadline(pair, expiry)

    def set_deadline(self, pair, expiry):
        pair.cancel_deadline = expiry
        self.event(expiry, "request_cancel", pair, expiry)
        self.event(expiry + self.delay, "confirm_cancel", pair, expiry)

    def arrive(self, pair, time, expiry):
        tape = self.day[pair.symbol]
        i = book(tape, time)
        # Post both legs only if both prices are still passive at arrival.
        if i is None or pair.bid >= tape.q["ask"][i] or pair.ask <= tape.q["bid"][i]:
            for leg in pair.legs.values():
                leg.update(status="rejected", finished=time)
                self.rejections.append(time)
            del self.live[pair.symbol]
            return
        for side, leg in pair.legs.items():
            leg.update(status="resting", ack=time)
            fill = passive_fill(tape, side, leg["limit"], pair.quantity, time, expiry + self.delay,
                                self.scenario, whole_shares=True)
            if fill:
                self.event(fill[0], "fill", pair, (side, int(fill[1])))

    def extend_opposite(self, pair, side, time):
        opposite = pair.legs[-side]
        expiry = time + self.opposite_wait
        if (not self.opposite_wait or self.halted or opposite["status"] != "resting"
                or expiry <= pair.cancel_deadline):
            return
        original = pair.cancel_deadline
        pair.extended = True
        opposite.update(request_cancel=expiry, extended_from=original)
        self.set_deadline(pair, expiry)
        # Keep the original order and queue. Only schedule a fill outside the
        # first scan, since anything within that window is already scheduled.
        fill = passive_fill(self.day[pair.symbol], -side, opposite["limit"], pair.quantity,
                            opposite["arrival"], expiry + self.delay, self.scenario, whole_shares=True)
        if fill and fill[0] > original + self.delay:
            self.event(fill[0], "fill", pair, (-side, int(fill[1])))

    def cancel(self, pair, time):
        for leg in pair.legs.values():
            if leg["status"] in ("pending", "resting"):
                leg.update(status="pending_cancel", cancel_sent=time)

    def confirm_cancel(self, pair, time):
        for leg in pair.legs.values():
            if leg["status"] in ("pending", "resting", "pending_cancel"):
                leg.update(status="cancelled", finished=time)
        if pair.inventory:
            pair.unwind_started = True
            order = dict(id=len(self.orders) + 1, symbol=pair.symbol, event="unwind",
                         time=time, arrival=time + self.delay, requested=abs(pair.inventory),
                         side=-1 if pair.inventory > 0 else 1, status="working", fills=pair.hedges)
            self.orders.append(order)
            self.event(time + self.delay, "unwind", pair, order)
        else:
            self.close(pair, time)

    def unwind(self, pair, order, time):
        tape = self.day[pair.symbol]
        i = book(tape, time)
        if i is not None and i not in pair.used_quotes:
            pair.used_quotes.add(i)
            side = order["side"]
            px, depth = ("ask", "az") if side == 1 else ("bid", "bs")
            qty = min(abs(pair.inventory), floor(tape.q[depth][i] * self.scenario.participation))
            if qty:
                price = float(tape.q[px][i])
                slip = price * self.scenario.slip / 1e4
                pair.hedges.append(dict(side=side, qty=qty, time=time, price=price + side * slip,
                                       slippage=slip * qty))
        if pair.inventory:
            self.event(time + 250 * MS, "unwind", pair, order)
        else:
            order["status"] = "filled"
            self.close(pair, time)

    def close(self, pair, time):
        if pair.inventory:
            raise ValueError("Cannot release an unbalanced quote pair")
        del self.live[pair.symbol]
        if not pair.fills:
            return
        trades = [dict(side=side, qty=qty, price=pair.legs[side]["limit"])
                  for side, (_, qty) in pair.fills.items()] + pair.hedges
        buy = sum(fill["qty"] * fill["price"] for fill in trades if fill["side"] == 1)
        sell = sum(fill["qty"] * fill["price"] for fill in trades if fill["side"] == -1)
        qty = sum(fill["qty"] for fill in trades if fill["side"] == -1)
        charges = fees(sell / qty, qty, self.scenario)
        borrow = pair.borrow if pair.borrow_due else 0
        first = min(fill[0] for fill in pair.fills.values())
        gross = sell - buy
        net = gross - charges - borrow
        self.pnl += net
        self.losses = self.losses + 1 if net < 0 else 0
        matched = min(pair.fills.get(1, (0, 0))[1], pair.fills.get(-1, (0, 0))[1])
        self.trades.append(dict(symbol=pair.symbol, net=net, gross=gross, fees=charges, borrow=borrow,
                                slippage=sum(fill["slippage"] for fill in pair.hedges),
                                turnover=buy + sell, entry=first, exit=time, hold=(time - first) / SECOND,
                                extended=pair.extended,
                                passive_quantity=matched, captured_spread=matched * (pair.ask - pair.bid),
                                reason="passive_pair" if not pair.hedges else "unwind"))

    def mark(self, time):
        value = self.capital + self.pnl
        for symbol, pair in self.live.items():
            if pair.fills:
                i = book(self.day[symbol], time)
                seed = pair.bid if pair.inventory > 0 else pair.ask
                field = "bid" if pair.inventory > 0 else "ask"
                mark = float(self.day[symbol].q[field][i]) if i is not None else seed
                value += (sum(-side * qty * pair.legs[side]["limit"] for side, (_, qty) in pair.fills.items())
                          - sum(fill["side"] * fill["qty"] * fill["price"] for fill in pair.hedges)
                          + pair.inventory * mark - (pair.borrow if pair.borrow_due else 0))
        self.high_water = max(value, self.high_water)
        self.drawdown = max(self.drawdown, self.high_water - value)
        self.equity.append([time, value])
        self.rejections = [t for t in self.rejections if t >= time - 60 * SECOND]
        if not self.halted and (self.losses >= self.config["loss_streak"]
                or value - self.capital <= -self.config["max_daily_loss"]
                or self.drawdown >= self.config["max_drawdown"]
                or len(self.rejections) >= self.config["rejects_per_min"]):
            self.halted = True
            for pair in self.live.values():
                if any(leg["status"] in ("pending", "resting", "pending_cancel") for leg in pair.legs.values()):
                    self.cancel(pair, time)
                    self.event(time + self.delay, "confirm_cancel", pair)

    def advance(self, until):
        while self.events and self.events[0][0] <= until:
            time, _, event, pair, value = heappop(self.events)
            if self.live.get(pair.symbol) is not pair:
                continue
            if event == "arrive":
                if any(leg["status"] == "pending" for leg in pair.legs.values()):
                    self.arrive(pair, time, value)
            elif event == "fill":
                side, qty = value
                leg = pair.legs[side]
                if leg["status"] in ("resting", "pending_cancel"):
                    pair.fills[side] = time, qty
                    pair.borrow_due |= pair.inventory < 0
                    leg.update(status="filled" if qty == pair.quantity else "partial_cancel",
                               quantity=qty, fill_time=time, finished=time)
                    if len(pair.fills) == 1:
                        self.extend_opposite(pair, side, time)
                    elif not pair.inventory:
                        self.close(pair, time)
                    elif pair.extended:
                        # Both orders are terminal. Only the residual position can trade.
                        self.confirm_cancel(pair, time)
            elif event == "request_cancel":
                if value == pair.cancel_deadline:
                    self.cancel(pair, time)
            elif event == "confirm_cancel":
                if not pair.unwind_started and (value is None or value == pair.cancel_deadline):
                    self.confirm_cancel(pair, time)
            elif event == "unwind":
                self.unwind(pair, value, time)
            self.mark(time)

    def run(self):
        market = self.day["QQQ"].f
        for second in range(60, len(market["mid"]) - 90, self.config["step"]):
            time = second * SECOND + self.scenario.feed_ms * MS
            self.advance(time)
            if self.halted:
                break
            self.mark(time)
            if self.halted or not market["ready"][second] or abs(market["r5"][second]) > 40:
                continue
            choices = [(quote, symbol) for symbol in self.day if symbol != "QQQ" and symbol not in self.live
                       if (quote := self.quote(symbol, second))]
            for quote, symbol in sorted(choices, key=lambda item: (-item[0][0], item[1])):
                self.post(symbol, quote, time)
        self.advance(self.end - 1)
        self.mark(self.end - 1)
        if self.live:
            raise ValueError(f"Unresolved inventory or orders at close: {sorted(self.live)}")
        return dict(start=self.capital, end=self.capital + self.pnl, net=self.pnl,
                    orders=self.orders, trades=self.trades, equity=self.equity, drawdown=self.drawdown,
                    peak_reserved=self.peak_reserved, halted=self.halted, denied=self.denied)


def market_summary(result, date):
    trades = result["trades"]
    entries = [o for o in result["orders"] if o["event"] == "entry"]
    row = {key: value for key, value in result.items() if key not in ("orders", "trades", "equity")}
    row.update(date=date, orders=len(entries), order_fills=sum("fill_time" in o for o in entries),
               round_trips=len(trades), both_passive=sum(t["reason"] == "passive_pair" for t in trades),
               extended=sum(t["extended"] for t in trades),
               unwinds=sum(t["reason"] == "unwind" for t in trades),
               passive_only_net=sum(t["net"] for t in trades if t["reason"] == "passive_pair"),
               unwind_net=sum(t["net"] for t in trades if t["reason"] == "unwind"))
    row.update({key: sum(t[key] for t in trades)
                for key in ("fees", "borrow", "gross", "slippage", "turnover", "captured_spread")})
    return row


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--data", type=Path, default=ROOT)
    parser.add_argument("--config", type=Path, default=Path("config/scalping.json"))
    parser.add_argument("--reference", type=Path, default=Path("runs/scalping-20261201-07/study.json"))
    parser.add_argument("--opposite-wait-seconds", type=int, choices=range(1, 61),
                        metavar="SECONDS", help="Also run a variant with this wait after the first fill")
    parser.add_argument("--output", type=Path, required=True)
    args = parser.parse_args()
    manifest_path = args.data / "scalp-manifest.json"
    manifest = json.loads(manifest_path.read_text())
    reference = json.loads(args.reference.read_text())
    if (not manifest["complete"] or manifest["feed"] != "sip" or manifest["missing"]
            or file_digest(manifest_path) != reference["manifest_sha256"]
            or file_digest(args.config) != reference["config_sha256"]):
        raise ValueError("Expected the verified SIP manifest and configuration from the combined study")
    cfg = json.loads(args.config.read_text())
    validate_config(cfg)
    if args.opposite_wait_seconds is not None and args.opposite_wait_seconds <= cfg["timeout"]:
        parser.error("--opposite-wait-seconds must exceed the initial quote timeout")
    args.output.mkdir(parents=True)
    study = dict(manifest_sha256=file_digest(manifest_path), config_sha256=file_digest(args.config),
                 reference_sha256=file_digest(args.reference), days=[],
                 quote_timeout_seconds=cfg["timeout"], opposite_wait_seconds=args.opposite_wait_seconds,
                 cases={name: vars(CASES[name]) for name in ("baseline", "conservative")})
    capital = {(name, strategy): float(cfg["capital"]) for name in study["cases"]
               for strategy in ("market_making", "combined")}
    if args.opposite_wait_seconds:
        capital.update({(name, "extended"): float(cfg["capital"]) for name in study["cases"]})
    original = {row["date"]: row for phase in ("development", "validation", "holdout")
                for row in reference[phase]["combined"]}
    for session in manifest["sessions"]:
        date = session["date"]
        day = load_day(args.data, manifest, session)
        candidates = signals(day, cfg)
        results = {}
        for name in study["cases"]:
            scenario = CASES[name]
            maker = MarketMaker(day, cfg, scenario, capital[name, "market_making"]).run()
            combined = Replay(day, cfg, scenario, capital=capital[name, "combined"]).run(candidates)
            if not combined["complete"]:
                raise ValueError(f"Combined study unresolved on {date} {name}")
            comparison = summary(combined, date)
            if name == "baseline" and any(comparison[k] != original[date][k] for k in ("net", "round_trips", "end")):
                raise ValueError(f"Baseline comparison failed to reproduce on {date}")
            results[name] = dict(market_making=market_summary(maker, date), combined=comparison)
            capital[name, "market_making"] = maker["end"]
            capital[name, "combined"] = combined["end"]
            save(args.output / f"{date}-{name}-market-making.json", maker)
            save(args.output / f"{date}-{name}-combined.json", combined)
            if args.opposite_wait_seconds:
                extended = MarketMaker(day, cfg, scenario, capital[name, "extended"],
                                       opposite_wait_seconds=args.opposite_wait_seconds).run()
                results[name]["extended"] = market_summary(extended, date)
                capital[name, "extended"] = extended["end"]
                save(args.output / f"{date}-{name}-extended.json", extended)
                print(f"{date} {name}: {args.opposite_wait_seconds}s after first fill "
                      f"{extended['net']:+.2f} ({len(extended['trades'])} cycles)", flush=True)
            print(f"{date} {name}: market making {maker['net']:+.2f} ({len(maker['trades'])} cycles), "
                  f"combined {combined['realized']:+.2f} ({len(combined['trades'])} trades)", flush=True)
        study["days"].append(dict(date=date, cases=results))
        save(args.output / "comparison.json", study)
        del day


if __name__ == "__main__":
    main()
