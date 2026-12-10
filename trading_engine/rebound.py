"""Long-only rebound research while QQQ is below its session open."""

from collections.abc import Callable, Iterable
from decimal import Decimal

from .backtest import BPS, SECOND, Quote, Session
from .late_day import ENTRY_SECONDS_BEFORE_CLOSE, TargetStopLateDayReplay


REBOUND_LOOKBACK_SECONDS = 60
STOCK_REFERENCE_MINUTES = 5
MINUTE = 60 * SECOND
SCAN_START_MINUTES = 30
SCAN_INTERVALS_MINUTES = (15, 30)


def rebound_checkpoints(open_ns: int, close_ns: int, *, scan_minutes: int | None = None) -> tuple[int, ...]:
    last = close_ns - ENTRY_SECONDS_BEFORE_CLOSE * SECOND
    if scan_minutes is not None:
        if scan_minutes not in SCAN_INTERVALS_MINUTES:
            raise ValueError("Rebound scan interval must be 15 or 30 minutes")
        return tuple(range(open_ns + SCAN_START_MINUTES * MINUTE, last + 1, scan_minutes * MINUTE))
    reference_start = last - REBOUND_LOOKBACK_SECONDS * SECOND - STOCK_REFERENCE_MINUTES * MINUTE
    return (last,) if reference_start >= open_ns else ()


class ScheduledEntryReplay(TargetStopLateDayReplay):
    scan = False

    def session(self, session: Session, quotes: Iterable[Quote]) -> None:
        scan_minutes = self.policy.rebound_scan_minutes if self.scan else None
        self.checkpoints = rebound_checkpoints(session.open_ns, session.close_ns, scan_minutes=scan_minutes)
        self.checks: list[dict] = []
        self.entry_attempts = 0
        self.begin_reference(self.checkpoints[0] if self.checkpoints else session.open_ns)
        super().session(session, quotes)
        if self.scan:
            self.days[-1][self.checks_key] = self.checks

    def begin_reference(self, cutoff: int) -> None:
        self.reference_end = cutoff - REBOUND_LOOKBACK_SECONDS * SECOND

    def initial_decision(self) -> dict:
        return {"entry_status": "session_too_short"}

    def scheduled_decisions(self, session: Session) -> list[tuple[int, Callable[[int], None]]]:
        scheduled = []
        for cutoff in self.checkpoints:
            scheduled.append((cutoff - REBOUND_LOOKBACK_SECONDS * SECOND, self.capture_reference))
            scheduled.append((cutoff, self.finish_check))
        return scheduled

    def capture_reference(self, cutoff: int) -> None:
        raise NotImplementedError

    def finish_check(self, cutoff: int) -> None:
        self.evaluate_entry(cutoff)
        self.checks.append(self.decision)
        if len(self.checks) < len(self.checkpoints):
            self.begin_reference(self.checkpoints[len(self.checks)])
            self.decision = self.initial_decision()

    def submit_candidate(self, quote: Quote, cutoff: int, score_bps: Decimal) -> None:
        if self.daily_halted or self.drawdown_halted:
            self.decision["entry_status"] = "risk_halt"
            return
        if self.pending or self.positions:
            self.decision["entry_status"] = "entry_position_or_order_open"
            return
        self.entry_attempts += 1
        self.decision.update(selected_symbol=quote.symbol, entry_attempt=self.entry_attempts)
        self.decision["entry_status"] = self.submit(
            quote, "buy", 0, self.entry_reason, momentum_bps=score_bps, decision_ns=cutoff,
        )


class ReboundReplay(ScheduledEntryReplay):
    decision_key = "rebound_decision"
    checks_key = "rebound_checks"
    entry_reason = "late_day_rebound"

    def begin_reference(self, cutoff: int) -> None:
        super().begin_reference(cutoff)
        self.reference_start = self.reference_end - STOCK_REFERENCE_MINUTES * MINUTE
        self.highs: dict[str, Decimal] = {}
        self.observed_minutes: dict[str, set[int]] = {}
        self.qqq_reference: Quote | None = None

    def process(self, quote: Quote) -> None:
        if self.reference_start <= quote.available_ns < self.reference_end:
            period = (quote.available_ns - self.reference_start) // MINUTE
            self.observed_minutes.setdefault(quote.symbol, set()).add(period)
            mid = quote.midpoint
            self.highs[quote.symbol] = max(self.highs.get(quote.symbol, mid), mid)
        super().process(quote)

    def capture_reference(self, cutoff: int) -> None:
        self.decision.update(reference_start_ns=self.reference_start, reference_end_ns=cutoff)
        if self.qqq is not None and self.fresh(self.qqq, cutoff):
            self.qqq_reference = self.qqq
            self.decision["qqq_reference_event_ns"] = self.qqq.event_ns

    def evaluate_entry(self, cutoff: int) -> None:
        self.decision["entry_cutoff_ns"] = cutoff
        qqq = self.qqq
        qqq_return = self.return_bps("QQQ", qqq, cutoff)
        self.decision["qqq_return_from_open_bps"] = qqq_return
        if qqq is None or qqq_return is None:
            self.decision["entry_status"] = "missing_qqq_open_or_entry"
            return
        self.decision["market_below_open"] = qqq_return < 0
        if qqq_return >= 0:
            self.decision["entry_status"] = "market_not_below_open"
            return
        if self.qqq_reference is None:
            self.decision["entry_status"] = "missing_qqq_minute_reference"
            return
        rebound = (qqq.midpoint / self.qqq_reference.midpoint - 1) * BPS
        self.decision["qqq_one_minute_return_bps"] = rebound
        if rebound <= 0:
            self.decision["entry_status"] = "qqq_not_rebounding"
            return
        if self.entry_attempts >= self.policy.rebound_max_entry_attempts:
            self.decision["entry_status"] = "entry_already_attempted"
            return
        self.select_breakout(cutoff)

    def select_breakout(self, cutoff: int) -> None:
        eligible = {}
        check = {}
        for symbol in sorted(self.current.universe):
            quote = self.last.get(symbol)
            if len(self.observed_minutes.get(symbol, ())) < STOCK_REFERENCE_MINUTES:
                check[symbol] = {"status": "missing_reference_minutes"}
                continue
            if quote is None or not self.fresh(quote, cutoff) or quote.available_ns < self.reference_end:
                check[symbol] = {"status": "missing_entry_quote"}
                continue
            high = self.highs[symbol]
            gap = (quote.midpoint / high - 1) * BPS
            if gap <= 0:
                status = "below_or_at_reference_high"
            elif not self.entry_quote_eligible(quote):
                status = "entry_quote_ineligible"
            else:
                status = "eligible"
                eligible[symbol] = (gap, quote)
            check[symbol] = dict(status=status, reference_high=high, entry_midpoint=quote.midpoint,
                                 breakout_bps=gap, entry_quote_event_ns=quote.event_ns)
        self.decision["stock_checks"] = check
        if not eligible:
            self.decision["entry_status"] = "no_eligible_breakout"
            return
        winner = max(eligible, key=lambda symbol: eligible[symbol][0])
        gap, quote = eligible[winner]
        self.submit_candidate(quote, cutoff, gap)
        if "selected_symbol" in self.decision:
            self.decision["selected_breakout_bps"] = gap


class IntradayReboundReplay(ReboundReplay):
    entry_reason = "intraday_rebound"
    scan = True
