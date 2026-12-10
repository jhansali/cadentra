---
name: backtesting-validation
description: Design, implement, or review historical trading simulations and research validation. Use for point-in-time replay, leakage checks, fill realism, walk-forward evaluation, and reproducible results.
---

# Backtesting Validation

## Activation

Use for historical replay, execution simulation, research splits, backtest reports, or validation before paper deployment. Use the strategy skill for defining the trading rules.

## Engineering best practices

- Use point-in-time data, including then-eligible listings and delistings, publication delays, and corporate actions as known at each cutoff. Preserve dataset revisions and the rule used for data availability. Disclose gaps and survivorship limitations. Limit claims when historical availability cannot be reconstructed.
- Reuse the runtime strategy, risk checks, and accounting semantics through an isolated simulated broker and clock. Match broker-supported order types, session eligibility, tick and lot constraints, settlement and cash rules, and long-only exposure.
- Evaluate chronologically with walk-forward windows and a reserved final holdout. Fit transforms inside each training window and purge overlapping outcome intervals or add gaps appropriate to the information horizon. Record parameter trials and benchmark under comparable fees and timing.

## Implementation guidelines

- Simulate signal availability, decision, order arrival, and fill eligibility as distinct times. Execute only against information after order eligibility. Keep raw executable prices separate from adjusted signals, and account for corporate actions once in the ledger.
- Model spread, latency slippage, liquidity and participation, partial fills, non-fills, rejected orders, market impact where material, and effective-dated fees. With OHLC-only data, specify a conservative policy or report bounds for ambiguous fills and intrabar ordering.
- Record code and config versions, data snapshot and feed, calendar, universe, execution and cost assumptions, dependency versions, and any simulation seeds. Report gross and net with benchmark, drawdown, exposure, turnover, sample size, and results across windows and cost stress scenarios.

## Common failure modes

- Filling at the close that generated the signal, granting a full fill when a limit touches a bar, or replaying corrected bar history as if corrections arrived on time.
- Reusing holdout results for tuning, combining adjusted prices with duplicate cash dividends, or treating Alpaca paper fills as a live execution model.

## Testing and verification

- Match a hand-calculated order, fill, cash, fee, position, and P&L ledger. Include a partial fill, a rejection or expiry, and a corporate action.
- Perturb future data, test fold boundaries that overlap outcome windows, replay the same manifest twice, and compare the event ledger and net results. Stress higher costs, lower liquidity, and slower execution, and report how conclusions change.

## Acceptance criteria

- An offline rerun from the manifest reproduces decisions, fills, and net metrics. Eligibility rules prevent look-ahead and impossible fills in tested cases. Before a promotion decision, compare holdout and stress results with the stated criteria. Flag readiness as unresolved when temporal or execution uncertainty could change that decision. Report the evidence, limitations, and remaining paper checks.

## Official documentation

- [Alpaca historical bars and adjustments](https://docs.alpaca.markets/us/reference/stockbars)
- [Alpaca paper simulation assumptions](https://docs.alpaca.markets/us/docs/paper-trading)
- [scikit-learn TimeSeriesSplit and its gap parameter](https://scikit-learn.org/stable/modules/generated/sklearn.model_selection.TimeSeriesSplit.html)
- [NYSE trading hours and calendars](https://www.nyse.com/trade/hours-calendars)
