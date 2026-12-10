# Parameter sensitivity

Six parameter combinations were defined before comparing December 1–3 results. The three highest-ranked advanced to December 4. The selection criterion prioritized net dollars and accepted an inactive result if it preserved more capital.

| Target anchor | Stop floor | Max hold | Entry timeout | Size | Dec 1–3 net / trades | Dec 4 net / trades |
|---|---:|---:|---:|---:|---:|---:|
| 0.03% | 0.05% | 5 s | 2 s | $100 | $0.00 / 0 | $0.00 / 0 |
| 0.05% | 0.10% | 15 s | 5 s | $200 | −$8.80 / 134 | −$3.83 / 30 |
| 0.10% | 0.10% | 30 s | 5 s | $200 | −$8.81 / 167 | −$1.32 / 11 |
| 0.15% | 0.15% | 60 s | 10 s | $300 | −$12.51 / 115 | — |
| 0.20% | 0.20% | 120 s | 10 s | $300 | −$20.85 / 120 | — |
| 0.10% | 0.15% | 300 s | 30 s | $200 | −$12.72 / 89 | — |

The 0.03% anchor advanced because its estimated-edge gate produced zero trades on all four prior sessions. Its December 7 result was negative. Dynamic targets and stops vary around the configured anchors. This bounded joint search compares full configurations and cannot identify an independently optimal target or holding period. [Frozen configuration](../runs/scalping-20261201-07/frozen.json)
