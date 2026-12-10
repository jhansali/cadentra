---
name: python-backend-engineering
description: Design or change the trading application's Python backend service, configuration, domain interfaces, and async resource lifecycle. Use for backend structure and integration seams across the trading pipeline.
---

# Python Backend Engineering

## Activation

Use for Python packages, service entry points, typed domain boundaries, dependency wiring, persistence interfaces, or async client lifecycle. Use the relevant domain skill as well when changing strategy, risk, execution, or data semantics.

## Engineering best practices

- Build a Python-first, asynchronous, event-driven backend. Keep the application surface backend-only, including operator controls. Keep strategy and risk calculations independent of SDK types, I/O, and LLM services.
- Use typed, validated records at boundaries. Represent cash, prices, and quantities with `Decimal` parsed from exact representations or with fixed-point integers. Specify units, tick and lot rules, and rounding at each conversion. Use aware UTC timestamps for facts and monotonic time for elapsed durations.
- Keep deployment settings separate from strategy configuration. Paper mode with Alpaca is the default. Validate explicit live activation, broker capability, endpoint, and account identity before enabling live writes. Production Robinhood access remains gated by API validation. Inject credentials at runtime from a secret provider or environment and redact them from diagnostics.

## Implementation guidelines

- Compose settings, clocks, repositories, feeds, broker adapters, and the risk gate once at the entry point. Make creation and cleanup of clients and tasks explicit. Use structured concurrency and timeouts. Bound queues and concurrency, and isolate blocking SDK calls or CPU work from the event loop.
- Route every submission and exposure-changing replacement through pre-trade risk validation. Keep cash-only and long-only constraints effective in every mode. Persist actionable state and the corresponding audit record consistently. Distinguish retryable reads, definite rejects, and broker writes with an unknown outcome.

## Common failure modes

- Starting tasks during imports, losing task exceptions, swallowing cancellation, and leaking sessions on partial startup.
- Deriving mode from whichever credentials exist, exposing secrets via config dumps, or letting adapter-specific floats and naive times enter the ledger.

## Testing and verification

- Test default and invalid configurations, credential redaction, exact value round trips, cancellation, and resource cleanup after startup failure.
- Exercise the service entry point offline with injected dependencies. Verify a valid intent reaches a fake broker through risk, a rejected intent produces no broker write, and missing live activation or capability blocks live writes.

## Acceptance criteria

- Startup defaults to Alpaca paper mode, rejects invalid mode/account combinations, and closes owned resources on shutdown. A reproducible offline run exercises the typed pipeline with no runtime LLM, credentials in source, or UI surface.

## Official documentation

- [Python asyncio tasks and cancellation](https://docs.python.org/3/library/asyncio-task.html)
- [Python decimal arithmetic](https://docs.python.org/3/library/decimal.html)
- [Python Packaging User Guide on pyproject.toml](https://packaging.python.org/en/latest/guides/writing-pyproject-toml/)
