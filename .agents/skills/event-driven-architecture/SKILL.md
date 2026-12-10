---
name: event-driven-architecture
description: Design or change async trading event contracts, queues, ordering, durable handoffs, replay, or idempotency. Use for delivery semantics and state transitions between trading components.
---

# Event-Driven Architecture

## Activation

Use for producer and consumer contracts, async dispatch, ordering and deduplication, crash recovery, or replay. Focus on behavior across component boundaries.

## Engineering best practices

- Separate observed events from commands that request effects. Version contracts and record stable event identity, source, event time, observed time, schema version, and correlation or causation IDs. Define event identity at the provider's documented scope.
- Define order only where required. Serialize conflicting account and order changes, including cross-symbol orders sharing cash. Specify deterministic merge rules for inputs, including timestamp ties, and record the applied order for replay. Specify handling for late data and provider corrections.
- Assume duplicates and interrupted processing wherever delivery guarantees are unclear. Size queues and document each overflow policy. Protect fills, risk outcomes, and execution commands from silent loss. Coalesce market updates only when consumers explicitly permit it and replay preserves the view used for decisions.

## Implementation guidelines

- Route market data to deterministic intent generation, then risk approval and execution. Use authoritative order and fill events to project account state. Tie deduplication and local state writes to one durable commit per effect. For durable cross-process publication, use a transactional outbox or equivalent and acknowledge input after commit.
- Persist broker intent identity before issuing a write. Resolve ambiguous results with broker reconciliation before deciding whether submission is safe. Quarantine invalid or unknown critical event schemas, record the affected state, and block trading dependent on it until reconciled.
- Give replay a simulated clock, versioned inputs, and a side-effect-free execution sink. Keep replay incapable of accessing the live submission path.

## Common failure modes

- Claiming exactly-once broker effects from queue delivery guarantees, acknowledging input before persistence, or using a timestamp by itself as a deduplication key.
- Letting scheduler arrival order decide cash allocation, or treating an in-memory queue as a recovery log.

## Testing and verification

- Inject duplicate, reordered, late, unknown-version, and burst traffic. Verify ordering scope, overflow behavior, and intent and fill identity.
- Interrupt processing before and after commit, publication, and broker acknowledgement. Restart and replay twice. Compare final projections, decisions, reservations, and outbound write counts.

## Acceptance criteria

- In-scope events have documented ordering, retry, acknowledgement, and overflow rules. Replay yields identical ordered decisions from the same recorded inputs and produces zero broker writes. Recovery applies each economic effect once or leaves an auditable unresolved state with dependent submission blocked.

## Official documentation

- [CNCF CloudEvents specification](https://cloudevents.io/)
- [Python asyncio queues and backpressure](https://docs.python.org/3/library/asyncio-queue.html)
- [PostgreSQL transaction isolation, when PostgreSQL is used](https://www.postgresql.org/docs/current/transaction-iso.html)
