"""Vectorized signal discovery; all decisions depend only on the prefix through second s."""
from dataclasses import dataclass
from decimal import Decimal
from math import ceil, floor, sqrt
from typing import Protocol

import numpy as np

from .research import ALPACA_RETAIL_EQUITY, SCENARIOS


@dataclass(frozen=True)
class Scenario:
    feed_ms: int = SCENARIOS["base"][1]
    latency_ms: int = SCENARIOS["base"][0].latency_ms
    slip: float = float(SCENARIOS["base"][0].slippage_bps)
    queue: float = 1.0
    participation: float = float(SCENARIOS["base"][0].participation)
    fee_factor: float = 1.0
    borrow_floor: float = 0.0


CASES = {
    "baseline": Scenario(),
    "optimistic": Scenario(25, 100, 0.5, 0.25, 0.2),
    "conservative": Scenario(100, 750, 3, 2, .05, 2, .01),
    "latency": Scenario(100, 750), "queue": Scenario(queue=2),
    "liquidity": Scenario(participation=.05), "fees": Scenario(fee_factor=2),
    "slippage": Scenario(slip=3), "borrow": Scenario(borrow_floor=.01),
}


@dataclass(frozen=True, slots=True)
class Signal:
    second: int
    symbol: str
    strategy: str
    side: int
    regime: str
    movement: float
    strength: float


def regimes(f, market, cfg):
    index = (market["trend"] + f["trend"]) / 2 + f["relative"] / 20 + f["ofi"]
    danger = (np.maximum(f["vol"], market["vol"]) > cfg["max_vol_bps"]) | (np.abs(market["r5"]) > 40)
    up = (index > cfg["trend"]) & (market["r15"] > 0) & (f["mid"] > f["vwap"])
    down = (index < -cfg["trend"]) & (market["r15"] < 0) & (f["mid"] < f["vwap"])
    return np.select([danger, up, down], ["unstable", "bullish", "bearish"], "sideways")


def capture(f, market, d, cfg):
    fair = .7 * f["micro"] + .3 * f["vwap"]
    return ((f["bps"] >= 2) & (d * (fair - f["mid"]) > 0) &
            (d * f["flow"] > .05) & (np.abs(f["r5"]) < 5))


def revert(f, market, d, cfg):
    return ((d * f["z"] < -cfg["deviation"]) & (d * (f["flow"] - f["prev_flow"]) > .15)
            & (d * f["flow"] > -.15) & (abs(f["trend"]) < cfg["trend"]))


def pullback(f, market, d, cfg):
    return ((d * f["r60"] > 0) & (d * market["r30"] > 0) & (d * f["r15"] < 0)
            & (d * f["r5"] > 0) & (d * f["flow"] > .1) & (d * f["slope"] > 0))


def momentum(f, market, d, cfg):
    return ((d * f["flow"] > cfg["flow"]) & (d * f["trade_flow"] > .2)
            & (d * f["imbalance"] > .1) & (d * f["ofi"] > 0)
            & (d * f["r5"] > 0) & (f["rvol"] >= 1))


# Side is fixed for C and D, symmetric for the other independent rules.
RULES = {"A": (capture, (1, -1)), "B": (revert, (1, -1)), "C": (pullback, (1,)),
         "D": (pullback, (-1,)), "E": (momentum, (1, -1))}


def signals(day, cfg):
    market = day["QQQ"].f
    result = []
    for symbol, tape in sorted(day.items()):
        if symbol == "QQQ":
            continue
        f = tape.f
        regime = regimes(f, market, cfg)
        ready = (f["ready"] & market["ready"] & (f["second"] % cfg["step"] == 0)
                 & (f["second"] < len(f["mid"]) - 90) & (regime != "unstable")
                 & (f["bps"] <= cfg["max_spread_bps"]) & (f["bps"] > 0))
        for name in cfg["strategies"]:
            rule, sides = RULES[name]
            for side in sides:
                mask = ready & rule(f, market, side, cfg)
                for i in np.flatnonzero(mask):
                    strength = abs(f["flow"][i]) + min(1, abs(f["z"][i]) / 3)
                    if name == "B":
                        move = abs(f["vwap"][i] / f["mid"][i] - 1) * 1e4
                    elif name == "A":
                        move = .65 * f["bps"][i] + f["vol"][i]
                    else:
                        move = abs(f["r5"][i]) + f["vol"][i] * (1 + strength)
                    result.append(Signal(int(i), symbol, name, side, str(regime[i]), float(move), float(strength)))
    return sorted(result, key=lambda item: (item.second, item.symbol, item.strategy))


@dataclass(frozen=True)
class Forecast:
    fill: float
    recovery: float
    stop: float
    timeout: float
    move_bps: float
    hold: float


class Predictor(Protocol):
    def predict(self, signal: Signal, distance: float, volatility: float, cfg: dict) -> Forecast: ...


class Prior:
    """Explicit, uncalibrated hypotheses. No fitting on held-out outcomes."""
    def predict(self, signal, distance, volatility, cfg):
        fill = min(.90, .20 + .06 * cfg["timeout"]) / (1 + max(0, distance))
        recovery = min(.8, .48 + .13 * signal.strength)
        stop = .6 * (1 - recovery)
        seconds = max(1, cfg["hold"] * (.8 - .25 * recovery))
        movement = signal.movement + .35 * volatility * sqrt(seconds)
        return Forecast(fill, recovery, stop, 1 - recovery - stop, movement, seconds)


def fees(price, quantity, scenario):
    qty = Decimal(str(quantity))
    return float(ALPACA_RETAIL_EQUITY.charge(Decimal(str(price)) * qty, qty, 2 * qty)) * scenario.fee_factor


def candidate(sig, f, cfg, scenario, predictor=Prior()):
    i, d = sig.second, sig.side
    bid, ask, mid = (float(f[k][i]) for k in ("bid", "ask", "mid"))
    fair = .8 * f["micro"][i] + .2 * f["vwap"][i]
    volatility = float(f["vol"][i])
    raw = [bid + .01 * x if d == 1 else ask - .01 * x for x in cfg["offsets"]]
    if len(raw) > 1:
        raw += [mid, f["micro"][i], f["vwap"][i], fair - d * mid * volatility / 1e4]
    ticks = sorted({floor(p * 100 + 1e-8) if d == 1 else ceil(p * 100 - 1e-8) for p in raw})
    best = None
    for tick in ticks:
        limit = tick / 100
        if not (bid - 1e-8 <= limit <= ask + 1e-8) or (limit >= ask if d == 1 else limit <= bid):
            continue
        size = min(cfg["size"], cfg["symbol_limit"])
        quantity = floor(size / limit * 1e6) / 1e6 if d == 1 and cfg["fractional_long"] else floor(size / limit)
        if quantity <= 0:
            continue
        distance = d * (mid - limit) * 1e4 / mid / max(1, volatility)
        p = predictor.predict(sig, distance, volatility, cfg)
        mark = d * (fair - limit) / mid * 1e4
        trend = 1.1 if sig.regime in ("bullish", "bearish") else .95
        cost = scenario.slip + .5 * f["bps"][i] + fees(limit, quantity, scenario) * 1e4 / (limit * quantity)
        if d == -1:
            cost += max(scenario.borrow_floor, cfg["borrow_apr"]) * 1e4 / 360
        target = min(20, max(3, cfg["target_bps"] * trend * .6 +
                              .4 * min(p.move_bps + cost, volatility * sqrt(cfg["hold"]) + f["bps"][i] + cost)))
        stop = min(40, max(cfg["stop_bps"], volatility * 2))
        edge = p.recovery * min(target, p.move_bps + mark) - p.stop * stop - cost
        score = edge * p.fill / (p.hold + cfg["timeout"] * (1 - p.fill))
        if edge > cfg["min_edge_bps"] and (best is None or score > best["score"]):
            best = dict(limit=limit, quantity=quantity, score=float(score), edge=float(edge),
                        target=float(target), stop=float(stop), forecast=vars(p))
    return best
