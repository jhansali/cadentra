# Five-session scalping results

The frozen configuration failed the December 7 holdout. The baseline lost **$0.25 on one completed trade**, the optimistic case lost **$0.27 on two trades**, and the conservative case submitted zero orders. The only baseline trade was a long SMCI order-flow momentum entry that stopped out after 0.63 seconds. Starting equity was $3,000.00 and final equity was $2,999.75.

The fixed, regime-filtered combined configuration was more active. It completed **206 round trips and lost $11.93** over the five sessions, a **−0.40%** return. It earned $0.33 on December 1 and lost money on the remaining four sessions.

| Session | Phase | Round trips | Net P&L | Ending equity |
|---|---|---:|---:|---:|
| December 1 | Development | 45 | +$0.33 | $3,000.33 |
| December 2 | Development | 102 | −$5.89 | $2,994.44 |
| December 3 | Development | 20 | −$3.25 | $2,991.19 |
| December 4 | Validation | 11 | −$1.32 | $2,989.87 |
| December 7 | Holdout | 28 | −$1.80 | $2,988.07 |

The combined run won 71 of 206 round trips, a 34.5% win rate. The average winner made $0.185 and the average loser lost $0.186 after costs. Expectancy was **−$0.058 per completed trade**. Peak-to-trough drawdown across the logged marks was $14.75. Gross turnover was $64,272 across both trade legs. Every replay ended flat, so closing unrealized P&L was zero to currency precision.

Keep all five rules out of the two-week Alpaca paper strategy trial for now. Order-flow momentum is the highest-priority candidate for further historical diagnosis because it produced 195 round trips as a standalone rule. Its negative expectancy makes it a research candidate. Gather fresh dates and compare it with cash, checking the price path immediately after passive fills before changing the targets or promoting it to paper.

[Run summary](../runs/scalping-20261201-07/study.json) · [Daily and cumulative equity data](../runs/scalping-20261201-07/equity.csv) · [Order, trade and intraday equity ledgers](../runs/scalping-20261201-07/ledgers/)
