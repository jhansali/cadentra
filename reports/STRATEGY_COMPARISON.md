# Strategy comparison

| Fixed standalone backtest | Five-day trades | Five-day net P&L | December 7 trades | December 7 net P&L |
|---|---:|---:|---:|---:|
| A · Passive spread capture | 67 | −$6.85 | 5 | −$1.13 |
| B · Mean reversion | 14 | −$1.81 | 3 | −$0.27 |
| C · Long pullback | 21 | −$2.03 | 4 | −$0.12 |
| D · Short bounce | 8 | −$0.90 | 2 | −$0.35 |
| E · Order-flow momentum | 195 | −$10.57 | 38 | −$1.70 |

Short bounce had the highest net result among standalone rules and only eight trades. Order-flow momentum generated the most winning round trips, 68, and had the largest loss among the five. The baseline combined book lost $8.24 on long trades and $3.69 on short trades. The standalone long-only and short-only comparisons lost $17.91 and $12.34, respectively. Enabling both directions changed the mix of entries and risk halts. The improvement versus the standalone long-only case does not establish a profitable short edge.

| Portfolio comparison | Five-day trades | Five-day P&L | December 7 P&L |
|---|---:|---:|---:|
| 30 stocks, regime filtered | 206 | −$11.93 | −$1.80 |
| 30 stocks, regime filter off | 289 | −$17.75 | −$3.15 |
| Prespecified 10-stock subset, regime filtered | 199 | −$8.23 | −$1.47 |
| 30 stocks, long-only, settlement-constrained | 94 | −$4.84 | −$0.30 |
| Cash | 0 | $0.00 | $0.00 |

An unfiltered day reached 147 round trips and the filtered combined day peaked at 102. The settlement-constrained portfolio peaked at 20. This shows that 25, 50 and 100 were mechanically possible with modeled immediate recycling. No evaluated day reached 200, and the higher activity did not yield consistent profits.

The earlier QQQ study is an execution reference for the overlapping December 3–4 dates. Its outcomes are independent symbol observations without shared cash, and its 30-second screen and quote-based execution differ from this portfolio simulation. [Earlier bid-versus-ask run](../runs/qqq-lead-lag-bid-vs-ask-20261204-213239.json)
