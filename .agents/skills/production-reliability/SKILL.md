---
name: production-reliability
description: Design or verify safe rollout, observability, incident response, and crash recovery for the trading backend. Use for operational readiness, trade enablement, failover, and reconciling orders after outages.
---

# Production Reliability

## Activation

Use for startup gates, health signals, alerting, deployments, credential rotation, disaster recovery, or incident procedures. Keep controls and telemetry backend-only.

## Engineering best practices

- Distinguish process liveness, dependency readiness, and readiness to trade. Trading readiness requires valid configuration and fresh, reconciled state for the account, orders, market data, session, and risk controls.
- Paper mode with Alpaca is the default. Keep Robinhood live disabled pending supported API validation and explicit operator activation. Bind live activation to the verified account, endpoint, and approved configuration. Preserve persisted halt state across deploy, failover, and restart.
- Define indicators and targets for actionable conditions such as feed age, order acknowledgement and unknown outcomes, reconciliation lag, and risk-gate health. Track queue age and failure counts. Correlate in-flight decisions and order records through IDs in audit logs and traces. Redact secrets and avoid sensitive or high-cardinality metric labels.

## Implementation guidelines

- Gate trade startup and restart on reconciling broker positions, cash, open orders and executions against durable intent and fill records. Allow one execution owner per account. Fence the broker write path itself when instances can overlap. Where fencing is unavailable, confirm the previous owner has lost write access before allowing takeover.
- On outage or threshold breach, stop new submissions, preserve queued state and reservations, continue processing updates and reconciliation when available, and follow the authorized cancel policy. Use bounded retries for safe reads. Reconcile ambiguous order writes before any resend. At recovery, expire stale unsent intents and revalidate applicable risk approvals against reconciled state. Restore readiness after checks pass and any required operator resume is recorded.
- Roll changes through offline replay and Alpaca paper before live activation. Define rollback behavior for schema, configuration, offsets, and in-flight orders. Keep versioned risk and strategy settings, scoped secrets, backup restore procedures, and a runbook with observable stop and resume criteria.

## Common failure modes

- Calling a responsive process safe to trade, automatically re-enabling order entry after a heartbeat, running two writers during rollout, or dropping unresolved orders during rollback.
- Alerting solely on HTTP errors while missing stale data, event backlog, or account drift.

## Testing and verification

- Drill feed loss, broker disconnect, storage outage, process crash after order submission, secret rotation, and restoring persistent state. Verify alerts, trade blocking, cancellation handling, and post-recovery reconciliation.
- Test deploy and rollback under in-flight partial fills and, where applicable, competing execution owners. Verify startup and restart with missing live activation, an active halt, a wrong account, or outstanding unknown orders.

## Acceptance criteria

- The rollout and runbook are executable in a non-live environment. Drills show unsafe entry stops, existing exposure remains visible, and recovery converges or stays blocked with an actionable reason. Live routes remain gated and each activation is auditable.

## Official documentation

- [Google SRE Workbook on implementing SLOs](https://sre.google/workbook/implementing-slos/)
- [OpenTelemetry semantic conventions](https://opentelemetry.io/docs/specs/semconv/)
- [Alpaca trade updates and stream behavior](https://docs.alpaca.markets/us/docs/websocket-streaming)
