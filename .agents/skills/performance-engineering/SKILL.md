---
name: performance-engineering
description: Measure or improve latency, throughput, event-loop health, or resource use in the Python trading backend. Use for profiling, capacity benchmarks, overload behavior, and performance regressions.
---

# Performance Engineering

## Activation

Use when diagnosing queue lag, slow decisions, CPU or memory pressure, backtest speed, or resource capacity. Establish evidence before changing the trading path.

## Engineering best practices

- Measure representative replay traffic and event shapes, including session-open bursts, reconnect catch-up, outages, and throttling. State workload, duration, hardware, interpreter, configuration, and instrumentation overhead.
- Set budgets using strategy freshness requirements and broker limits. Measure queue depth and age, event-loop lag, throughput, tail latency, CPU, memory, and dropped or deferred events. Attribute data arrival delay, internal processing, and broker round-trip separately. Use monotonic clocks for in-process elapsed time.
- Profile representative stages first. Prefer bounded queues, concurrency limits, or algorithmic improvements when measurements support them. Preserve decision ordering, precise accounting, and the mandatory risk gate through optimizations.

## Implementation guidelines

- Time ingestion, feature and signal calculation, risk, durable commit, and broker acknowledgement separately. For cross-host measurements, document clock synchronization and uncertainty. Use metrics that expose delayed processing even when offered load exceeds accepted load.
- Bound batching and waiting by event age. Isolate blocking I/O or heavy CPU work and verify transfer overhead. Keep cancellation and fill processing responsive under market data load. Coalesce only explicitly permitted data and preserve the recorded view used by strategy replay.
- Define overload behavior before tuning. Block decisions on stale input, preserve critical order and fill effects through durable processing or explicit fail-closed recovery, and respect broker quotas during catch-up.

## Common failure modes

- Reporting mean latency alone, benchmarking only warm caches or quiet feeds, hiding backpressure by dropping work, or adding unbounded tasks to increase apparent throughput.
- Improving latency by changing rounding, bypassing durability or risk, or introducing scheduling-dependent decisions.

## Testing and verification

- Compare repeated baseline and candidate runs with identical input and resources. Report latency percentiles, sustained and burst throughput, memory peaks, dropped/deferred events, and recovery lag.
- During sustained overload and recovery, compare decision and accounting results for accepted input, verify safety behavior, and check for growing queues or memory after load subsides.

## Acceptance criteria

- The change meets the stated budget under the specified load, with reported measurement conditions and trade-offs. Overload behavior is bounded and observable. Trading invariants, replay outcomes, and exact quantities remain equivalent for the same accepted inputs.

## Official documentation

- [Python guidance for developing with asyncio](https://docs.python.org/3/library/asyncio-dev.html)
- [Python monotonic performance counters](https://docs.python.org/3/library/time.html#time.perf_counter_ns)
- [Python timeit for isolated microbenchmarks](https://docs.python.org/3/library/timeit.html) and [tracemalloc allocation tracing](https://docs.python.org/3/library/tracemalloc.html)
