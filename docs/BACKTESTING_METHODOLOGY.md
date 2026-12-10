# Scalping backtest methodology

```sh
.venv/bin/python -m unittest discover -s tests
.venv/bin/python -m trading_engine.scalp_study \
  --config config/scalping.json --data data/scalp-sip --output runs/scalping-reproduction
```

The run uses December 1–3 for a six-configuration search. It selects the three highest-net configurations for December 4 validation, ranking ties by the worst day and intraday drawdown. It writes the December 4 winner to `frozen.json` before evaluating December 7. Each sensitivity run starts the final session with $3,000. Fixed-rule comparisons carry cash forward between sessions. Report rows identify day and phase. Trade counts, net results and regime splits are derived from the order and trade ledgers. A five-session run is a feasibility study.

The replay stages decisions, routing, acknowledgement, fills, cancellation requests and confirmations. At acceptance it uses a fresh as-of quote and rejects limits that would be immediately marketable. A passive fill needs qualifying trade volume strictly through the fixed limit after order arrival and enough volume to consume the assumed queue. Only a size-capped portion of the first qualifying print fills. The simulator models cancellation in flight for timed-out entries and closes the first partial lot with the remaining entry quantity canceled in the simulator. Queue depth is estimated from displayed best-side liquidity. Exchange routing, hidden liquidity and within-venue priority are unavailable. Sensitivities vary arrival and cancel latency, assumed queue, displayed participation, fees, slippage and short borrow cost.

Exit triggers observe executable bids or offers. Exits then take liquidity after routing delay, use capped displayed size and may fill over several observations. A position with unresolved inventory at close invalidates the run. A per-trade net result deducts modeled sale and share fees from the fill-price P&L, then deducts borrow. Spread is measured against the local midpoint, and a passive entry can improve that benchmark. Exits already reflect spread and slippage. The fees use the November 17 Alpaca fee schedule already used by the project. [Alpaca fee disclosures](https://alpaca.markets/disclosures)

The main scenario simulates cash collateral with 1× gross exposure and allows immediate recycling after exits. A separate long-only case locks used cash until the next eligible session. Short proceeds never fund new positions. The main short case assumes easy-to-borrow status and a $2,000 equity minimum. Stress adds a daily charge based on round lots. Actual historical locates, restriction notices, Alpaca house margin and account-specific eligibility require independent evidence. Alpaca restricts fractional short sales and paper executions omit exchange queue priority. [Alpaca margin and borrow rules](https://docs.alpaca.markets/us/docs/margin-and-short-selling) · [Fractional orders](https://docs.alpaca.markets/us/docs/fractional-trading) · [Paper simulation](https://docs.alpaca.markets/us/docs/paper-trading)

The order lifecycle here is an offline research model. Broker submission, state recovery from a connection loss and live reconciliation require a paper adapter. Per-day data audits cover ordering and staleness, with historical safety restrictions modeled by configurable symbol exclusions and a conservative stress case.
