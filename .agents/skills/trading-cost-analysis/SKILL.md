---
name: trading-cost-analysis
description: Model or measure equity trading costs and net execution quality. Use for commissions and pass-through fees, spread, slippage, market impact, capacity, cost calibration, and reconciling actual fees with estimates.
---

# Trading Cost Analysis

## Activation

Use when defining execution assumptions, estimating cash or strategy economics, reviewing backtest net returns, or reconciling fill costs and broker statements.

## Engineering best practices

- Separate explicit fees from execution costs embedded in fill prices and from opportunity costs of unfilled quantity. Use signed, size-weighted comparisons to a named benchmark. State benchmark time, eligible quote source, coverage, and units.
- Version fee schedules by effective date, broker, account, instrument, and side. Model applicable commissions and pass-through charges, including minimums, caps, exemptions, rounding and the point of aggregation. Use the account's published schedule and confirmations for customer charges. SEC and FINRA schedules establish regulatory inputs, which can differ from customer billing.
- Model spread, latency slippage, liquidity, participation limits, partial fills, and market impact when material. Apply supported order type, time-in-force, session, tick, lot, cash, and settlement rules. For missing depth or quotes, use disclosed, conservative scenarios and report uncertainty.

## Implementation guidelines

- Measure signed execution cost per filled quantity as `side_sign × (fill_price − benchmark_price) × fill_quantity`, with `+1` for buys and `−1` for sells. Use arrival midpoint for an arrival benchmark when supported. Use decision-to-arrival and arrival-to-fill components only with consistent prices and quantities. Keep unfilled opportunity cost separate from accounting P&L.
- Charge fees once at the correct billing granularity and use precise currency and quantity arithmetic. If fills already model crossing the spread or market impact, include those costs in attribution without deducting them again from net P&L. Pass fee ceilings into cash reservation where relevant.
- Calibrate with eligible quotes, execution records, and confirmed charges. Segment diagnostics by size, liquidity, session, and order type where data permits. Separate paper observations, model assumptions, and actual charges. Document data scarcity and stress costs before drawing a net-performance conclusion.

## Common failure modes

- Treating commission-free as cost-free, copying one broker's rounding rules to another, or using present-day fee rates in historical periods.
- Double-counting spread and slippage, applying per-order caps per fill, or overlooking partial and unfilled orders when measuring execution quality.

## Testing and verification

- Check buy/sell signs, multiple fills, a zero fill, effective-date transitions, waived fees, precision, rounding, caps, and aggregation using hand-calculated examples.
- Reconcile realized fees and cash against available broker confirmations or statement fixtures. Compare gross and net P&L and run spread, latency, and liquidity sensitivity scenarios.

## Acceptance criteria

- Every material assumption and fee is traceable to a source, date, and model version. Tests reconcile modeled fees and net P&L without duplicate charges. Results state the benchmark, exclusions, and uncertainty in unobserved live execution costs.

## Official documentation

- [Alpaca brokerage disclosures and fee schedules](https://alpaca.markets/disclosures) and [paper fill limitations](https://docs.alpaca.markets/us/docs/paper-trading)
- [Robinhood U.S. trading fees](https://robinhood.com/us/en/support/articles/trading-fees-on-robinhood/) and [disclosure library](https://robinhood.com/us/en/legal/)
- [SEC fee rate advisories](https://www.sec.gov/rules-regulations/fee-rate-advisories) and [FINRA member regulatory fees](https://www.finra.org/rules-guidance/rulebooks/corporate-organization/section-1-member-regulatory-fees)
