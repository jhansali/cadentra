---
name: quantitative-trading
description: Specify or implement deterministic equity strategies, features, signals, portfolio targets, or position sizing. Use for research-to-runtime strategy behavior and the interpretation of strategy evidence.
---

# Quantitative Trading

## Activation

Use when defining or changing the trading hypothesis, universe rules, feature availability, signal thresholds, rebalance rules, or intended holdings. Apply backtesting validation when testing historical performance claims.

## Engineering best practices

- Define the economic hypothesis, benchmark, decision schedule, data availability assumptions, and conditions that invalidate the signal. Choose evaluation metrics and thresholds before examining the final holdout.
- Express strategy logic as a deterministic transformation of versioned inputs, config, and prior state. Keep LLMs, broker calls, implicit wall-clock reads, and mutable global state outside the decision function.
- Specify the eligible universe as of decision time. Document corporate-action treatment, price convention, warm-up and missing-data rules, and how ties resolve. Compare expected edge with realistic execution costs and liquidity constraints.

## Implementation guidelines

- Consume only observations available at the decision cutoff. State when each feature first becomes usable, including bar close, publication delay, and corrections. For cross-symbol rankings, set a shared availability cutoff and a deterministic eligibility rule for missing or late members. Define behavior at session transitions and under stale or incomplete input.
- Turn signals into cash-funded long-only targets or intents. Define sizing, cash allocation when multiple signals compete, rounding, turnover controls, and the no-trade outcome. Route all intents through the same risk gate before submission.
- Record relevant input IDs, strategy/config versions, decision time, and reason codes for orders and significant no-trade outcomes. Use explicit numerical tolerances for research calculations and stable tie-breaking before order sizing. Version and seed any stochastic research or simulation inputs and keep production decisions deterministic.

## Common failure modes

- Trading a bar's close using a signal first computed from that close, leaking today's constituents into past universes, or using fills priced from adjusted research series.
- Tuning to the holdout, reporting only gross returns, treating paper fills as evidence of live capacity, or rounding a target into an unfundable order.

## Testing and verification

- Use hand-worked cases for thresholds, warm-up, missing and stale data, tied ranks, and competing targets. Perturb future data and verify earlier intents are identical.
- Replay the same ordered input and config twice. Compare intents and reason codes. Compare chronological out-of-sample net returns, drawdown, exposure, turnover, and sensitivity against the benchmark.

## Acceptance criteria

- The strategy has an executable, reproducible rule specification and emits traceable long-only intents. Evaluation identifies the benchmark, out-of-sample period, net costs, and sensitivity. Decisions from the same inputs are identical and eligible for independent risk review.

## Official documentation

- [Alpaca historical equity bar adjustments and symbol mapping](https://docs.alpaca.markets/us/reference/stockbars)
- [scikit-learn on data leakage and preprocessing](https://scikit-learn.org/stable/common_pitfalls.html)
- [NumPy random reproducibility guarantees, when used in research](https://numpy.org/doc/stable/reference/random/compatibility.html)
