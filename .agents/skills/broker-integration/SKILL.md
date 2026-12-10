---
name: broker-integration
description: Build or validate broker execution adapters, Alpaca paper trading, and candidate Robinhood equity API access. Use for authentication, capability checks, order lifecycle, ambiguous writes, and broker reconciliation.
---

# Broker Integration

## Activation

Use for broker account, position, order or fill operations, execution adapter contracts, and validating supported production access. Use `market-data-engineering` for Alpaca feed ingestion.

## Engineering best practices

- Default to Alpaca paper trading. Keep paper endpoints, credentials, account IDs, and persisted state isolated from production. Keep Robinhood as the intended production broker pending validation. Require explicit live activation for the validated account and endpoint and a mandatory risk decision for each submission or replacement.
- Use official authorized APIs and runtime-injected secrets. Keep SDK responses and credentials at the adapter boundary. Use bounded asynchronous calls, respect rate limits, and distinguish rejection, transient read failure, and uncertain order writes.
- Treat Alpaca paper fills as lifecycle evidence. Model the latency, fees, impact, liquidity and queue effects the paper venue omits when assessing execution realism.

## Implementation guidelines

- Define supported order types, quantity and price increments, time in force, sessions, cash restrictions, and replace/cancel behavior per account. Reject unsupported combinations before submission. Use only capabilities the account and adapter can enforce.
- Persist approved intent and a stable client order identifier before writing. On timeout or lost acknowledgement, preserve the reservation and reconcile by client ID or other broker-supported correlation against orders and fills. Require broker-supported proof before declaring absence. An isolated lookup miss may reflect delayed visibility. Resend under the same identity only when documented broker semantics make that safe. Otherwise halt affected submission and escalate the unresolved state.
- Consume Alpaca `trade_updates` and reconcile with authenticated account, order, and execution snapshots at startup and after gaps. Buffer stream updates during reconciliation and merge idempotently. Use a provider cursor when supported. Otherwise verify convergence across overlapping observations and keep affected submissions blocked while completeness or exposure is uncertain. Preserve partial fills, fill corrections, unknown statuses, and cancel/replace races.
- For Robinhood, obtain written authorization and verify a documented equity interface for the intended deterministic backend and account. Record sources, verified capabilities, test evidence, and unresolved gaps for authentication, non-interactive operation, permissions, order correlation, lifecycle and fill visibility, cash rules, and recovery. A crypto interface or the dedicated Agentic Trading product alone cannot establish those capabilities. Keep live disabled until validation and explicit activation. Avoid private endpoints, reverse-engineered clients, and UI automation.

## Common failure modes

- Retrying a timed-out create under a new ID, treating acceptance or cancellation requests as final, or translating broker state into a smaller model that silently drops partial fills.
- Using paper behavior to infer Robinhood features, or treating an available credential as permission to route live.

## Testing and verification

- Run offline contract fixtures for successful and rejected orders, unknown outcomes, duplicate and late fills, disconnects, throttling, and replace/cancel races. Assert default and invalid configurations produce zero live writes.
- Use separately configured Alpaca paper checks when in scope. Verify reconciliation and recorded lifecycle under restart. Validate Robinhood eligibility from official evidence and approved non-live tests where available.

## Acceptance criteria

- Paper is the default and adapter contracts prove an ambiguous operation cannot produce duplicate economic effects. Broker state converges with the local ledger or leaves an auditable block. Robinhood live access requires documented capability evidence and explicit activation.

## Official documentation

- [Alpaca paper trading](https://docs.alpaca.markets/us/docs/paper-trading) and [order placement and lifecycle](https://docs.alpaca.markets/us/docs/orders-at-alpaca)
- [Alpaca lookup by client order ID](https://docs.alpaca.markets/us/reference/getorderbyclientorderid) and [trade update stream](https://docs.alpaca.markets/us/docs/websocket-streaming)
- [Robinhood third-party API authorization](https://robinhood.com/us/en/support/articles/third-party-connections/) and [Agentic Trading account and platform scope](https://robinhood.com/us/en/support/articles/agentic-trading-overview/)
