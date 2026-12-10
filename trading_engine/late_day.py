"""S1 late-day relative-strength signal for historical replay."""

from collections.abc import Callable, Iterable, Iterator
from dataclasses import replace
from decimal import Decimal

from .backtest import BPS, SECOND, Policy, Position, Quote, Replay, Session


OPENING_SECONDS = 30 * 60
OPEN_REFERENCE_SECONDS = 30
ENTRY_SECONDS_BEFORE_CLOSE = 30 * 60
ENTRY_LOOKBACK_SECONDS = 60


def target_stop_policy(policy: Policy) -> Policy:
    return replace(policy, take_profit=Decimal("0.0020"), stop_loss=Decimal("0.0015"))


class LateDayReplay(Replay):
    take_profit_enabled = False
    decision_key = "s1_decision"

    def initial_decision(self) -> dict:
        return {"opening_status": "session_too_short", "entry_status": "no_opening_leader"}

    def session(self, session: Session, quotes: Iterable[Quote]) -> None:
        self.open_midpoints: dict[str, Decimal] = {}
        self.qqq: Quote | None = None
        self.qqq_event_ns = -1
        self.leader: str | None = None
        self.opening_lead_bps: Decimal | None = None
        self.entry_reference: Quote | None = None
        self.decision = self.initial_decision()
        super().session(session, self.timed_quotes(session, quotes))
        self.days[-1][self.decision_key] = self.decision

    def scheduled_decisions(self, session: Session) -> list[tuple[int, Callable[[int], None]]]:
        opening_cutoff = session.open_ns + OPENING_SECONDS * SECOND
        entry_cutoff = session.close_ns - ENTRY_SECONDS_BEFORE_CLOSE * SECOND
        reference_cutoff = entry_cutoff - ENTRY_LOOKBACK_SECONDS * SECOND
        if opening_cutoff >= entry_cutoff:
            return []
        scheduled = [(opening_cutoff, self.select_leader)]
        if opening_cutoff <= reference_cutoff:
            scheduled.append((reference_cutoff, self.capture_entry_reference))
        scheduled.append((entry_cutoff, self.evaluate_entry))
        return scheduled

    def timed_quotes(self, session: Session, quotes: Iterable[Quote]) -> Iterator[Quote]:
        scheduled = self.scheduled_decisions(session)
        if not scheduled:
            yield from quotes
            return
        timers = iter(scheduled)
        timer = next(timers, None)
        for quote in quotes:
            # Observe all quotes available at the cutoff before firing the timer.
            while timer is not None and timer[0] < quote.available_ns:
                cutoff, evaluate = timer
                evaluate(cutoff)
                timer = next(timers, None)
            if quote.symbol == "QQQ" and session.open_ns <= quote.event_ns <= quote.available_ns < session.close_ns:
                self.observe_benchmark(quote)
            yield quote
        while timer is not None:
            cutoff, evaluate = timer
            evaluate(cutoff)
            timer = next(timers, None)

    def observe_benchmark(self, quote: Quote) -> None:
        if not quote.valid and quote.event_ns >= self.qqq_event_ns:
            self.qqq = None
            self.qqq_event_ns = quote.event_ns
        elif quote.valid and self.fresh(quote, quote.available_ns) and (
            quote.event_ns > self.qqq_event_ns or (quote.event_ns == self.qqq_event_ns and self.qqq is None)
        ):
            self.qqq = quote
            self.qqq_event_ns = quote.event_ns
            self.record_open(quote)

    def record_open(self, quote: Quote) -> None:
        if quote.available_ns <= self.current.open_ns + OPEN_REFERENCE_SECONDS * SECOND:
            self.open_midpoints.setdefault(quote.symbol, quote.midpoint)

    def process(self, quote: Quote) -> None:
        self.record_open(quote)
        if self.pending or self.positions:
            self.manage_position(quote)

    def fresh(self, quote: Quote, cutoff: int) -> bool:
        return quote.available_ns <= cutoff and cutoff - quote.event_ns <= self.policy.quote_age_seconds * SECOND

    def return_bps(self, symbol: str, quote: Quote | None, cutoff: int) -> Decimal | None:
        if quote is None or symbol not in self.open_midpoints or not self.fresh(quote, cutoff):
            return None
        return (quote.midpoint / self.open_midpoints[symbol] - 1) * BPS

    def select_leader(self, cutoff: int) -> None:
        self.decision["opening_cutoff_ns"] = cutoff
        qqq_return = self.return_bps("QQQ", self.qqq, cutoff)
        self.decision["opening_qqq_return_bps"] = qqq_return
        if qqq_return is None:
            self.decision["opening_status"] = "missing_opening_qqq"
            return
        if qqq_return <= 0:
            self.decision["opening_status"] = "qqq_not_up"
            return
        ranked = {}
        for symbol in sorted(self.current.universe):
            stock_return = self.return_bps(symbol, self.last.get(symbol), cutoff)
            if stock_return is not None:
                ranked[symbol] = stock_return - qqq_return
        self.decision["opening_relative_bps_by_symbol"] = ranked
        if not ranked or max(ranked.values()) <= 0:
            self.decision["opening_status"] = "no_positive_leader"
            return
        self.leader = max(ranked, key=ranked.__getitem__)
        self.opening_lead_bps = ranked[self.leader]
        self.decision.update(opening_status="leader_selected", leader=self.leader,
                             opening_lead_bps=self.opening_lead_bps)

    def capture_entry_reference(self, cutoff: int) -> None:
        self.decision["one_minute_cutoff_ns"] = cutoff
        if self.leader is None:
            return
        quote = self.last.get(self.leader)
        if quote is not None and self.fresh(quote, cutoff):
            self.entry_reference = quote
            self.decision["one_minute_reference_event_ns"] = quote.event_ns

    def evaluate_entry(self, cutoff: int) -> None:
        self.decision["entry_cutoff_ns"] = cutoff
        if self.leader is None:
            return
        qqq_return = self.return_bps("QQQ", self.qqq, cutoff)
        quote = self.last.get(self.leader)
        stock_return = self.return_bps(self.leader, quote, cutoff)
        if qqq_return is None:
            status = "missing_entry_qqq"
        elif quote is None or stock_return is None:
            status = "missing_entry_leader"
        elif stock_return <= qqq_return:
            self.decision["entry_lead_bps"] = stock_return - qqq_return
            status = "lost_relative_lead"
        else:
            self.decision["entry_lead_bps"] = stock_return - qqq_return
            one_minute_return = None
            if self.entry_reference is not None:
                one_minute_return = (quote.midpoint / self.entry_reference.midpoint - 1) * BPS
            self.decision["one_minute_return_bps"] = one_minute_return
            if self.daily_halted or self.drawdown_halted or self.positions or self.pending:
                status = "risk_halt"
            elif one_minute_return is None:
                status = "missing_one_minute_reference"
            elif one_minute_return <= 0:
                status = "stock_not_up_last_minute"
            elif not self.entry_quote_eligible(quote):
                status = "entry_quote_ineligible"
            else:
                status = self.submit(quote, "buy", 0, "late_day_relative_strength",
                                     momentum_bps=self.opening_lead_bps, decision_ns=cutoff)
        self.decision["entry_status"] = status

    def exit_reason(self, quote: Quote, position: Position) -> str | None:
        reason = super().exit_reason(quote, position)
        if reason in {"session_close", "risk_halt", "stop_loss"} or (self.take_profit_enabled and reason == "take_profit"):
            return reason
        return None


class TargetStopLateDayReplay(LateDayReplay):
    take_profit_enabled = True
