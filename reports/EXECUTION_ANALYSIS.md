# Execution analysis

The fixed combined baseline submitted **331 entry orders**, with **206 fills** (62.2%) and **65 partial fills** among those entries. Another 72 orders canceled without a fill and 53 were rejected. Of the 206 round trips, 96 exited on stops and 50 reached their target trigger. A target trigger signals the exit request. The executable price can change during routing.

| Five-day attribution | Combined baseline |
|---|---:|
| Gross fill-price trading P&L | −$7.81 |
| Explicit transaction fees | $4.12 |
| Modeled borrow, assumed easy-to-borrow | $0.00 |
| Net trading P&L | −$11.93 |
| Exit slippage embedded in gross | $3.21 |
| Net signed spread embedded in gross | $8.74 |

The losses preceded explicit fees. Aggressor trade volume through a passive limit often accompanied adverse price movement. The overall run recorded more stop exits than target exits, and improvements at individual passive entries did not offset adverse moves and exit costs.

| Frozen December 7 scenario | Entries filled / sent | Net P&L |
|---|---:|---:|
| Optimistic | 2 / 3 | −$0.27 |
| Baseline | 1 / 1 | −$0.25 |
| Conservative | 0 / 0 | $0.00 |
| Slower routing only | 1 / 1 | −$0.17 |
| Longer assumed queue only | 1 / 1 | −$0.25 |
| Lower participation only | 1 / 1 | −$0.25 |
| Higher fees only | 0 / 0 | $0.00 |
| Higher slippage only | 0 / 0 | $0.00 |
| Borrow stress only | 1 / 1 | −$0.25 |

Scenario costs affect both the entry expected-edge gate and the realized ledger. A zero row under stress means the simulator found no eligible entry. Slower routing changed the prices of a single trade. It cannot establish an execution advantage. The holdout's baseline trade was long, so its borrow stress result is silent on short economics. [Detailed run](../runs/scalping-20261201-07/study.json)
