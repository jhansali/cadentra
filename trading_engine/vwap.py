"""Up-market relative-strength entries on a session VWAP reclaim."""

from collections.abc import Iterable
from dataclasses import dataclass
from decimal import Decimal

from .backtest import Policy, Quote, Session, FeeSchedule
from .rebound import MINUTE, ScheduledEntryReplay


VWAP_SCAN_MINUTES = 15
VWAP_MAX_ENTRY_ATTEMPTS = 3
BAR_DELAY_MINUTES = 1


@dataclass(frozen=True, slots=True)
class MinuteBar:
    start_ns: int
    vwap: Decimal
    volume: int


def running_vwap(bars: list[MinuteBar], opened_ns: int) -> list[Decimal]:
    values: list[Decimal] = []
    price_volume = Decimal(0)
    volume = 0
    for bar in bars:
        if bar.start_ns != opened_ns + len(values) * MINUTE:
            break
        price_volume += bar.vwap * bar.volume
        volume += bar.volume
        values.append(price_volume / volume)
    return values


def available_vwap(series: list[Decimal], opened_ns: int, cutoff: int) -> Decimal | None:
    # Each bar is usable one minute after it has finished.
    through = (cutoff - opened_ns) // MINUTE - BAR_DELAY_MINUTES
    return series[through - 1] if 0 < through <= len(series) else None


class VWAPPullbackReplay(ScheduledEntryReplay):
    decision_key = "vwap_decision"
    checks_key = "vwap_checks"
    entry_reason = "vwap_pullback"
    scan = True

    def __init__(self, policy: Policy, fees: FeeSchedule, subsectors: dict[str, str], *,
                 minute_bars_by_day: dict[str, dict[str, list[MinuteBar]]]):
        super().__init__(policy, fees, subsectors)
        self.minute_bars_by_day = minute_bars_by_day

    def session(self, session: Session, quotes: Iterable[Quote]) -> None:
        bars = self.minute_bars_by_day.get(session.day.isoformat(), {})
        self.vwap_by_symbol = {symbol: running_vwap(bars.get(symbol, []), session.open_ns)
                               for symbol in session.universe}
        super().session(session, quotes)

    def begin_reference(self, cutoff: int) -> None:
        super().begin_reference(cutoff)
        self.reference_quotes: dict[str, Quote] = {}

    def capture_reference(self, cutoff: int) -> None:
        self.decision["reference_cutoff_ns"] = cutoff
        self.reference_quotes = {symbol: quote for symbol, quote in self.last.items()
                                 if self.fresh(quote, cutoff)}

    def vwap_at(self, symbol: str, cutoff: int) -> Decimal | None:
        return available_vwap(self.vwap_by_symbol[symbol], self.current.open_ns, cutoff)

    def evaluate_entry(self, cutoff: int) -> None:
        self.decision["entry_cutoff_ns"] = cutoff
        qqq_return = self.return_bps("QQQ", self.qqq, cutoff)
        self.decision["qqq_return_from_open_bps"] = qqq_return
        if qqq_return is None:
            self.decision["entry_status"] = "missing_qqq_open_or_entry"
            return
        self.decision["market_above_open"] = qqq_return > 0
        if qqq_return <= 0:
            self.decision["entry_status"] = "market_not_above_open"
            return
        if self.entry_attempts >= self.policy.rebound_max_entry_attempts:
            self.decision["entry_status"] = "entry_already_attempted"
            return

        candidates = {}
        diagnostics = {}
        for symbol in sorted(self.current.universe):
            quote = self.last.get(symbol)
            stock_return = self.return_bps(symbol, quote, cutoff)
            if quote is None or stock_return is None:
                diagnostics[symbol] = {"status": "missing_stock_open_or_entry"}
                continue
            relative = stock_return - qqq_return
            status = "not_outperforming_qqq"
            diag = {"relative_return_bps": relative, "entry_midpoint": quote.midpoint}
            if relative > 0:
                status = self.check_reclaim(quote, cutoff, diag)
                if status == "eligible":
                    candidates[symbol] = (relative, quote)
            diagnostics[symbol] = dict(diag, status=status)
        self.decision["stock_checks"] = diagnostics
        if not candidates:
            self.decision["entry_status"] = "no_eligible_vwap_reclaim"
            return
        winner = max(candidates, key=lambda symbol: candidates[symbol][0])
        relative, quote = candidates[winner]
        self.submit_candidate(quote, cutoff, relative)
        if "selected_symbol" in self.decision:
            self.decision["selected_relative_return_bps"] = relative

    def check_reclaim(self, quote: Quote, cutoff: int, diagnostics: dict) -> str:
        reference = self.reference_quotes.get(quote.symbol)
        if reference is None:
            return "missing_minute_reference_quote"
        reference_vwap = self.vwap_at(quote.symbol, self.reference_end)
        entry_vwap = self.vwap_at(quote.symbol, cutoff)
        if reference_vwap is None or entry_vwap is None:
            return "missing_completed_minute_bars"
        diagnostics.update(reference_midpoint=reference.midpoint, reference_vwap=reference_vwap,
                           entry_vwap=entry_vwap, reference_quote_event_ns=reference.event_ns,
                           entry_quote_event_ns=quote.event_ns)
        if reference.midpoint >= reference_vwap or quote.midpoint <= entry_vwap or quote.midpoint <= reference.midpoint:
            return "no_upward_vwap_cross"
        if not self.entry_quote_eligible(quote):
            return "entry_quote_ineligible"
        return "eligible"
