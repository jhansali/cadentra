"""Dip recovery with a resting 50-cent-per-share profit limit."""

from collections.abc import Callable, Iterable
from dataclasses import dataclass, replace
from decimal import Decimal, ROUND_CEILING

from .backtest import BPS, CENT, FLATTEN_SECONDS_BEFORE_CLOSE, SECOND, FeeSchedule, Policy, Quote, Session
from .late_day import ENTRY_SECONDS_BEFORE_CLOSE, LateDayReplay, target_stop_policy
from .rebound import MINUTE, SCAN_START_MINUTES
from .vwap import MinuteBar, available_vwap, running_vwap


SYMBOL = "AAPL"
ENTRY_BUDGET = Decimal("3000")
DIP_AMOUNT = Decimal("0.30")
RECOVERY_AMOUNT = Decimal("0.10")
PROFIT_PER_SHARE = Decimal("0.50")
HIGH_LOOKBACK_MINUTES = 5
RECOVERY_MINUTES = 5
VWAP_TREND_MINUTES = 15


def aapl_dip_policy(policy: Policy, *, stop_per_share: Decimal | None = None) -> Policy:
    return replace(target_stop_policy(policy), initial_cash=ENTRY_BUDGET, entry_notional=ENTRY_BUDGET,
                   invested_limit=Decimal(1), subsector_limit=Decimal(1), max_positions=1,
                   reuse_sale_proceeds=True, size_entry_to_budget=True, stop_loss_per_share=stop_per_share)


@dataclass(slots=True)
class Dip:
    low: Decimal
    expires_ns: int


class DipReplay(LateDayReplay):
    def __init__(self, policy: Policy, fees: FeeSchedule, subsectors: dict[str, str], *,
                 minute_bars_by_day: dict[str, dict[str, list[MinuteBar]]], symbol: str | None = SYMBOL,
                 rising_vwap: bool = False):
        super().__init__(policy, fees, subsectors)
        self.minute_bars_by_day = minute_bars_by_day
        self.symbol = symbol
        self.rising_vwap = rising_vwap
        self.decision_key = f"{symbol.lower()}_dip" if symbol is not None else "basket_dip"

    def session(self, session: Session, quotes: Iterable[Quote]) -> None:
        if self.symbol is not None and session.universe != {self.symbol}:
            raise ValueError(f"The dip strategy requires a {self.symbol}-only replay universe")
        self.symbols = sorted(session.universe)
        bars = self.minute_bars_by_day.get(session.day.isoformat(), {})
        self.vwaps = {symbol: running_vwap(bars.get(symbol, []), session.open_ns) for symbol in self.symbols}
        self.minute_highs: dict[str, dict[int, Decimal]] = {symbol: {} for symbol in self.symbols}
        self.dips: dict[str, Dip] = {}
        self.checks: list[dict] = []
        super().session(session, quotes)

    def initial_decision(self) -> dict:
        return {"checks": self.checks}

    def scheduled_decisions(self, session: Session) -> list[tuple[int, Callable[[int], None]]]:
        first = session.open_ns + SCAN_START_MINUTES * MINUTE
        last = session.close_ns - ENTRY_SECONDS_BEFORE_CLOSE * SECOND
        return [(cutoff, self.evaluate_entry) for cutoff in range(first, last + 1, MINUTE)]

    def process(self, quote: Quote) -> None:
        symbol = quote.symbol
        minute = (quote.available_ns - self.current.open_ns) // MINUTE
        midpoint = quote.midpoint
        highs = self.minute_highs[symbol]
        highs[minute] = max(midpoint, highs.get(minute, midpoint))
        dip = self.dips.get(symbol)
        if dip is not None and quote.available_ns <= dip.expires_ns:
            dip.low = min(dip.low, midpoint)

        position = self.positions.get(symbol)
        order = self.pending.get(symbol)
        if position and order and order.reason == "take_profit" and self.exit_reason(quote, position):
            self.pending.pop(symbol).status = "exit_required"
        if self.pending or self.positions:
            self.manage_position(quote)
        position = self.positions.get(symbol)
        if position is not None and position.exit_trigger is None and symbol not in self.pending:
            target = (position.entry_vwap + PROFIT_PER_SHARE).quantize(CENT, rounding=ROUND_CEILING)
            self.submit(quote, "sell", position.quantity, "take_profit", sell_limit_price=target,
                        sell_expiry_ns=self.current.close_ns - FLATTEN_SECONDS_BEFORE_CLOSE * SECOND)

    def evaluate_entry(self, cutoff: int) -> None:
        if self.daily_halted or self.drawdown_halted:
            self.dips.clear()
            self.checks.append(dict(entry_cutoff_ns=cutoff, entry_status="risk_halt"))
            return
        if self.pending or self.positions:
            self.dips.clear()
            self.checks.append(dict(entry_cutoff_ns=cutoff, entry_status="entry_position_or_order_open"))
            return
        candidates = []
        for symbol in self.symbols:
            check = {"entry_cutoff_ns": cutoff}
            if self.symbol is None:
                check["symbol"] = symbol
            self.checks.append(check)
            candidate = self.entry_candidate(symbol, cutoff, check)
            if candidate is not None:
                quote, recovery_bps = candidate
                check["entry_status"] = "another_stock_selected"
                candidates.append((-recovery_bps, symbol, quote, check))
        if candidates:
            negative_recovery_bps, symbol, quote, check = min(candidates)
            del self.dips[symbol]
            check["entry_status"] = self.submit(quote, "buy", 0, f"{self.decision_key}_reclaim",
                                                momentum_bps=-negative_recovery_bps, decision_ns=cutoff)

    def entry_candidate(self, symbol: str, cutoff: int, check: dict) -> tuple[Quote, Decimal] | None:
        quote = self.last.get(symbol)
        series = self.vwaps[symbol]
        vwap = available_vwap(series, self.current.open_ns, cutoff)
        if quote is None or not self.fresh(quote, cutoff) or vwap is None:
            self.dips.pop(symbol, None)
            check["entry_status"] = "missing_quote_or_vwap"
            return
        midpoint = quote.midpoint
        check.update(midpoint=midpoint, session_vwap=vwap)
        dip = self.dips.get(symbol)
        if dip is not None and cutoff > dip.expires_ns:
            del self.dips[symbol]
            dip = None
            check["prior_dip_expired"] = True
        if dip is None:
            self.mark_dip(symbol, cutoff, midpoint, vwap, check)
            return
        low = dip.low
        recovery = midpoint - low
        check.update(dip_low=low, recovery=recovery)
        if recovery < RECOVERY_AMOUNT or midpoint <= vwap:
            check["entry_status"] = "waiting_for_recovery"
            return
        if not self.entry_quote_eligible(quote):
            check["entry_status"] = "entry_quote_ineligible"
            return
        if self.rising_vwap:
            earlier = available_vwap(series, self.current.open_ns, cutoff - VWAP_TREND_MINUTES * MINUTE)
            check["earlier_session_vwap"] = earlier
            if earlier is None:
                check["entry_status"] = "missing_vwap_trend_reference"
                return
            if vwap <= earlier:
                check["entry_status"] = "vwap_not_rising"
                return
        return quote, recovery / low * BPS

    def mark_dip(self, symbol: str, cutoff: int, midpoint: Decimal, vwap: Decimal, check: dict) -> None:
        minute = (cutoff - self.current.open_ns) // MINUTE
        highs = [self.minute_highs[symbol].get(offset) for offset in range(minute - HIGH_LOOKBACK_MINUTES, minute)]
        if any(high is None for high in highs):
            check["entry_status"] = "missing_reference_minutes"
            return
        high = max(highs)
        check["prior_five_minute_high"] = high
        if high - midpoint >= DIP_AMOUNT and midpoint < vwap:
            expires = cutoff + RECOVERY_MINUTES * MINUTE
            self.dips[symbol] = Dip(midpoint, expires)
            check.update(entry_status="dip_armed", dip_expires_ns=expires)
        else:
            check["entry_status"] = "no_dip"


SingleStockDipReplay = AAPLDipReplay = DipReplay
