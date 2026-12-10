---
name: trading-risk-management
description: Implement or verify the mandatory pre-trade risk gate for equities. Use for cash and inventory reservations, exposure limits, trading halts, kill switches, and preventing leveraged or short orders.
---

# Trading Risk Management

## Activation

Use when changing order eligibility, position and cash limits, risk reservations, breach handling, or any entry point that can submit or replace an order. Apply the same core controls in paper, live, and simulated execution.

## Engineering best practices

- Require a deterministic risk decision for every order, including exits, manual intents, and replacements. Bind approval to exact order parameters, account, mode, policy version, and a valid reservation. Keep cancellation and reconciliation available during a halt where the broker permits them.
- Enforce cash funding and long-only holdings even when the broker exposes margin or short capability. Normalize eligible spendable cash under the account's actual settlement and funds-availability rules. Cap it by applicable broker constraints and account for open and ambiguous orders without double-counting broker-side holds.
- Fail closed on missing or stale account, order, quote, or session state needed for validation. Check explicitly configured size, position, portfolio exposure, trading rate, price and loss limits as applicable. Attach stable reject codes and the deciding state versions.

## Implementation guidelines

- Validate symbols, tradability, session and halt state, order type, time in force, ticks, and lots. Size buys against enforceable worst-case price, remaining cash, and fees. Reject unbounded buys when the adapter cannot guarantee the cash limit. Reserve available holdings before a sell and keep the projected position nonnegative.
- Serialize conflicting validations and reserve funds or shares atomically with approval. Revalidate expired, invalidated, or changed approvals before sending. Move partial fills from reserved to booked exposure, and retain exposure for the remaining quantity. Size replace reservations for the worst supported combined exposure of old and new orders, or block replacement until the old order is reconciled. Release unused reserves after broker-confirmed terminal state with fills reconciled or broker-supported proof of absence.
- Persist kill-switch and breach state across restart. On a halt, block new orders, retain reservations, reconcile outstanding exposure, and audit any subsequent operator-authorized resume. Route any liquidation orders through the same gate.

## Common failure modes

- Treating margin buying power as cash, approving two orders against the same balance, assuming pending cancel frees inventory, or exempting sell orders from validation.
- Passing a stale or reusable approval into broker execution, or estimating a market order's cost without an enforceable cash bound.

## Testing and verification

- Test exact and one-increment-over limits, stale data, cash versus margin balances, unsettled proceeds, overlapping sells, concurrent buys, and unexpectedly late or duplicate fills.
- Assert the broker sees zero submissions after a denied decision or halt. Exercise reservation rebuild, cancellation races, and a restart with unknown order outcomes.

## Acceptance criteria

- Every reachable submission path requires a valid risk approval. Concurrency and recovery tests show no overspending or overselling through app-controlled orders. Unexpected broker state is reconciled and affected order entry stays blocked until it is safe to resume.

## Official documentation

- [Alpaca order validation and lifecycle](https://docs.alpaca.markets/us/docs/orders-at-alpaca)
- [Alpaca account fields and buying-power definitions](https://docs.alpaca.markets/us/reference/getaccount-1)
- [SEC investor bulletin on U.S. T+1 settlement](https://www.investor.gov/introduction-investing/general-resources/news-alerts/alerts-bulletins/investor-bulletins/new-t1-settlement-cycle-what-investors-need-know-investor-bulletin)
