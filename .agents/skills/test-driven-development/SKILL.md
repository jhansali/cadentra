---
name: test-driven-development
description: Drive Python trading backend changes with failing behavior tests, deterministic fixtures, and regression checks. Use when implementing or fixing behavior, building test seams, or evaluating test evidence.
---

# Test-Driven Development

## Activation

Use for a feature or bug fix with observable behavior, a new test harness, or a request to verify trading invariants. Add tests for the behavior affected by the task and preserve existing contracts.

## Engineering best practices

- Define the expected outcome at the normal entry point. Write the smallest test that fails for the intended reason, run it, implement the behavior, and refactor with the affected suite green. For a defect, retain a minimal reproducer.
- Use direct unit tests for deterministic domain rules and state transitions. Verify adapters against representative, sanitized provider payloads. Add integration coverage where correctness depends on actual persistence, transactional boundaries, startup configuration, or concurrency.
- Keep the default test suite independent of the network, credentials, broker availability, wall time, and LLMs. Use fake clocks, captured or synthetic events, and isolated storage. Make paper integration checks opt-in with verified paper credentials and endpoint.

## Implementation guidelines

- Test observable intent, broker calls, ledger changes, and reason codes through the public seam. Assert absence of a broker write for denial, disabled live mode, stale state, and failed reconciliation where applicable.
- Coordinate race tests with barriers, events, or injected failure points. Exercise duplicate delivery, partial fills, fill/cancel races, restart, and uncertain broker acknowledgement on affected paths. For repeatable randomized tests, keep the seed or reproducer.
- Use parameterized boundary tests for ticks, quantity, available cash, session transitions, and limits. Use stateful tests when an invariant spans order sequences. Compare economically meaningful values and decisions with hand-calculated examples.

## Common failure modes

- Testing private call order, sleeping to arrange concurrency, bypassing the risk path in tests, and letting mocks hide async or persistence contract drift.
- Treating a coverage percentage or passing paper smoke test as evidence that adverse cases work.

## Testing and verification

- Confirm the new regression or behavior test fails with the old behavior, then passes with the change. Run the smallest relevant suite while iterating and the impacted suites before completion.
- Repeat timing-sensitive tests. Inspect expected failures and verify offline execution. Report exact commands, results, and any checks blocked by missing infrastructure.

## Acceptance criteria

- Tests distinguish the intended behavior from the prior or missing behavior and cover relevant failure outcomes. Default tests run deterministically offline with zero live writes. Verification evidence states what ran and what remains unverified.

## Official documentation

- [pytest fixtures and monkeypatching](https://docs.pytest.org/en/stable/how-to/monkeypatch.html)
- [Python AsyncMock](https://docs.python.org/3/library/unittest.mock.html#unittest.mock.AsyncMock)
- [Hypothesis stateful testing](https://hypothesis.readthedocs.io/en/latest/stateful.html)
