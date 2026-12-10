# Codex handoff — autonomous equity trading engine

**Status:** greenfield specification | **Mode:** paper by default and throughout the initial phase | **Scope:** backend/CLI only

## 1. Mission and working agreement

Build a Python-first, event-driven application that autonomously discovers, ranks, buys and sells liquid NASDAQ-listed technology equities, using many small long-only positions and recycling available capital after confirmed exits. Target 20% annualized net trading return (after trading costs, before personal income taxes) as a research objective, not a promised return or a reason to force trades. The user starts with $1,000 and plans to contribute $1,000 every two weeks. Do not assume deposits have occurred; use actual confirmed balances or explicit simulated cash-flow events. No frontend, browser dashboard, web server, LLM in the trading path, leverage, shorting, options, crypto, or overnight positions in v1.

Alpaca is the initial paper broker and market-data provider. Robinhood is the intended production execution broker **only if** its official interfaces, account eligibility, automation terms, order semantics, rate limits, buying power and latency are verified. Never reverse-engineer private APIs, automate a consumer login, or assume an MCP interface is suitable for unattended low-latency execution. If the official Robinhood integration is not viable, document the blocker and propose Alpaca live or another supported broker; do not silently switch brokers or enable real orders.

Focus the initial implementation on Alpaca paper trading. Once the paper system is ready, run it for two weeks on live Alpaca market data with simulated orders. Complete that trial before implementing the remaining scope. Backtest before the trial and continue out-of-sample validation afterward. Actual live trading requires separate explicit user authorization and all gates below.

### Codex instructions

1. Inspect the repository and existing instructions first; preserve existing work. If empty, bootstrap only after writing requirements, architecture, decisions and a task backlog.
2. Create root `AGENTS.md` with invariant rules in this document. Maintain traceability from story IDs to tests and verification evidence. Make small coherent commits; do not push, deploy, or place live orders without authorization.
3. Prefer simple deterministic code, official SDKs, type hints and dependency injection. Do not implement speculative infrastructure or premature Rust migration.
4. Resolve open external facts from official documentation and record URL, date checked, limits and implications. Do not invent API capabilities or mark untested claims verified.
5. For each story: implement, test, run lint/type checks, document evidence and remaining limitations. Never claim passing tests that were not run. Never expose keys or account identifiers in logs or commits.
6. No runtime network access in unit tests; use fixtures/fakes. External integration tests must be opt-in and paper-only unless separately authorized.

## 2. Parameters and requirements

All thresholds below are initial research hypotheses, configurable and versioned. Do not optimize them on the evaluation set.

| Parameter | Initial value / policy |
|---|---|
| Initial simulated equity | $3,000 USD |
| Contributions | $1,000 every 14 days, external cash flow only |
| Universe | NASDAQ-listed technology equities, plus explicitly approved technology-related industries |
| Benchmarks | QQQ and SMH, signal-only; not traded in v1 |
| Direction | Long only, no borrowing |
| Position size | Exactly one whole share per entry, subject to settled cash and aggregate exposure limits |
| Maximum positions | 10 including pending entries; cash reservation may reduce this |
| Take profit | +0.10% baseline, measured from actual entry fill VWAP |
| Stop loss | −0.05% baseline, measured from actual entry fill VWAP |
| Adaptive target research | 0.15–0.40% TP; 0.10–0.25% SL, not enabled by default |
| Maximum quoted spread | 0.03% baseline; assess against expected net edge |
| Holding time | 5 minutes baseline, configurable; test shorter horizons |
| Daily loss guard | 0.50% of start-of-session equity, adjusted for external cash flows |
| Annual research objective | 20% compounded return, after execution costs, before personal taxes |
| Drawdown research limit | 5% from flow-adjusted equity high-water mark; halt pending review |
| Trading frequency | 20–50 completed round trips/day planning hypothesis, no minimum or forced trade quota |
| Engineering capacity | At least 100 completed round trips/day in simulation, subject to limits |
| Data | Alpaca free IEX streaming, historical IEX and SIP where entitled |
| Streaming budget | 30 unique symbols total, including benchmarks and all held/pending symbols; verify current entitlement |
| Trading session | Regular US equity session only; calendar-aware, no new entries near close |
| Fixed recurring budget | $0 initially; optional paid data/cloud requires explicit approval |

A completed trade means a position lifecycle from zero to positive quantity and back to zero; multiple partial fills are not multiple completed trades. Maintain both round-trip and order/fill counts. Do not treat a quoted price touch as a fill. Stop losses are not guaranteed prices. No minimum trade count. No mandatory daily profit target.

## 3. Architecture

```text
Universe metadata + batched REST snapshots/history
                 |
          Universe scanner ----> Subscription manager
                                      |
Alpaca IEX WebSocket ------------> Data normalization / health
                                      |
                           Rolling features / benchmarks
                                      |
                         Strategy signals / ranking
                                      |
                       Portfolio + risk + reservations
                                      |
                              Order manager
                             /             \
                    Alpaca paper       Robinhood (gated)
                             \             /
                         Order updates / reconciliation
                                      |
                          Ledger + persistence + metrics
                                      |
                            CLI / offline reports
```

One process initially, with bounded asynchronous queues, a single authoritative writer for order/portfolio state, and isolated blocking SDK calls if required. Use a monotonic clock for latency and wall-clock UTC for event timestamps; convert only for session/calendar display. Use exchange calendars for holidays, half-days and DST. Use explicit clock injection and deterministic replay. Prioritize broker/order events over market-data backlog; on stale/overflowed data, invalidate signals and block new entries rather than silently trading outdated information. Separate signal production from side-effectful execution. No distributed services, Kafka, Redis, Kubernetes, HTTP server or GUI in MVP.

### Suggested stack

Python 3.12+ (confirm SDK compatibility), uv, asyncio, alpaca-py, HTTPX only where necessary, Pydantic Settings, NumPy, Polars, PyArrow/Parquet, DuckDB for analytics, SQLite WAL for transactional state, Typer CLI, structlog, pytest/pytest-asyncio/Hypothesis, Ruff, mypy, pytest-cov, py-spy, GitHub Actions. Pin dependencies in `uv.lock`. Use Decimal or integer ticks/minor units at financial/order boundaries; floating point is acceptable for statistical features with documented tolerances. No credentials in configuration files. Prefer macOS local deployment; optional Docker only if useful.

```text
.agents/skills/
.github/workflows/ci.yml
AGENTS.md
README.md
handoff.md
pyproject.toml
uv.lock
.env.example
.gitignore
Makefile
config/{paper,backtest}.toml
docs/{REQUIREMENTS,ARCHITECTURE,STRATEGIES,THREAT_MODEL,BROKER_CAPABILITIES,OPERATIONS,BACKTEST_PROTOCOL,BACKLOG,VERIFICATION}.md
src/trading_engine/
  cli/  config/  domain/  clock/  market_data/  scanner/
  indicators/  strategies/  signals/  risk/  portfolio/
  execution/  brokers/  persistence/  backtesting/
  analytics/  accounting/  observability/
tests/{unit,integration,regression,simulation,performance}/
notebooks/  scripts/
```

### Domain contracts

Define immutable typed events: Quote, TradePrint, Bar, MarketStatus, Signal, OrderIntent, RiskDecision, OrderUpdate, Fill, PositionSnapshot, CashFlow, DataHealth. Include symbol, source/feed, UTC source/receipt timestamps, sequence or event ID where available, schema version. Define MarketDataProvider (subscribe/unsubscribe, snapshot, historical, health), Broker (capabilities, account, positions, open orders, submit/cancel/replace, order events, reconcile), Strategy (features -> signal), Clock and Ledger protocols. The strategy cannot call the broker. Paper, replay and live share domain/risk code; execution and clock adapters differ.

## 4. Market data and stock discovery

Use official Alpaca docs to verify current free entitlements, symbol counting, quote/trade subscriptions, IEX snapshot access, request limits, historical SIP access and licensing for use with another broker. Previously discussed limits: 30 unique streamed equity symbols, 200 historical requests/min, SIP historical data older than 15 minutes on basic plan, $99/month premium. These are assumptions until verified against current official docs/account. IEX is live single-venue data, not national best bid/offer or full-depth market data. SIP is consolidated top-of-book/trades, not Level 2. Do not mix feeds without labeling and evaluating differences.

- Build an eligible universe from broker asset metadata plus an explicit dated sector/industry classification source; do not assume exchange metadata includes industry. NASDAQ listing is not equivalent to trading only on NASDAQ. Exclude non-common-stock instruments, leveraged ETFs, inactive/untradable/halted symbols and unsupported order types. Benchmarks exempt from trade eligibility.
- Use batched snapshots/history for broad discovery (target hundreds if quotas allow). Rank on liquidity, relative volume (same time-of-day baseline where possible), short-horizon volatility, spread and relative momentum. Avoid penny/illiquid names via configurable price/volume filters; research initial $10–$100 preference, not a rigid rule unless validated.
- Scan broad universe every 30–60 seconds, rerank every 10–30 seconds, rotate streams every 1–5 minutes, subject to measured quotas and stability. Use hysteresis/minimum dwell time to prevent churn. Broad scan is not continuous tick monitoring; document missed-opportunity bias.
- Always pin QQQ/SMH and all held symbols, pending orders and exit/reconciliation states. Remaining slots are dynamic candidates. With 10 held/pending unique names and 2 benchmarks, 18 candidate slots remain; with no positions, 28. Enforce <=30 unique symbols across trade/quote/bar subscriptions as applicable. Verify server acknowledgments; unsubscribe before adding when at capacity. Never evict an active position. Warm features before eligibility.
- Validate quotes (positive sizes/prices, ask >= bid, freshness), handle duplicates, late/out-of-order events, missing data, reconnect with exponential backoff/jitter, restore subscriptions and warmup. Use source timestamp age and local receipt age. During feed outages block entries and preserve independent broker-side exit protections where supported.
- Persist raw/replayable events and normalized features with data provenance, session, feed, configuration hash, and schema version. Bound retention and disk use; never log secrets. Batch disk writes off critical path.

## 5. Trading strategy specification

The take-profit is an exit rule, not an entry signal. Implement independent research strategies and compare on identical event streams. Start with simple, auditable rules and no ML. Every candidate signal carries timestamp, feature values, strategy ID/version, reason, estimated cost, proposed horizon and invalidation condition.

### S0 — fixed-target baseline

Use a documented positive short-term momentum entry gate plus common liquidity and risk filters. Use a fixed +0.10% take profit and −0.05% stop loss. Optionally add a seeded random-entry control for research. Establish a benchmark for incremental strategy value.

### S1 — sector-relative momentum

Compute log or percentage midquote returns at 5s, 15s, 30s, 60s and 5m with sufficient valid history. Compare stock returns against QQQ and subsector benchmark (SMH for semiconductors); estimate beta only from prior data, or use a documented unit-beta baseline. Require positive short-term momentum, positive relative strength, reasonable volatility and volume confirmation, and no adverse market-regime veto. Use a simple threshold score; all thresholds fitted only on training data. Do not assume causation or that relative strength implies future gains.

### S2 — sector-relative mean reversion

Compute rolling residual returns vs benchmark, rolling mean/std or robust z-score using prior observations. Identify negative residual deviation followed by stabilization/recovery, in a non-adverse market regime. Require sufficient variance, liquidity, tight spreads, and evidence of recovery; reject strong downward trend or known adverse events where data available. Avoid averaging down. Test exit toward mean versus percentage target; all v1 exits remain bounded by common risk/time rules.

### S3 — VWAP reversion / conventional momentum

Track session VWAP from actual trades (label feed-specific VWAP), short-horizon trend and relative volume. Evaluate recovery toward VWAP and momentum breakout as separate strategies, not conflated signals. Do not use end-of-session VWAP or future bars.

### S4 — adaptive hybrid (research after S0–S3)

Classify regime using prior rolling benchmark trend, realized volatility and spread: trending -> momentum, sideways -> mean reversion, ambiguous/stale/adverse -> no trade. Test volatility-aware percentage exit bands within configured limits. Never lower required net edge just to trade more. Top-of-book bid/ask size imbalance is an optional feature; do not describe it as full market order flow. Defer full depth and ML until supported data and sample size exist.

### Ranking and calibration

First use deterministic threshold gates and documented score components; scores are not probabilities. Later estimate probability of TP before SL within the horizon using logistic regression or another calibrated model trained on historical events. Include timeout/other exits rather than assuming every trade hits a barrier. For binary illustration only:

`EV = p_win * avg_gain - (1 - p_win) * avg_loss - round_trip_cost`

At +0.10% and −0.05%, a hypothetical 0.03% round-trip cost and 60% win rate imply an expected 0.01% per deployed dollar. The break-even win rate is 53.33%. With 25 trades of $100 each, that hypothetical edge implies $0.25 per day if buying power permits. Evaluate actual fill-based outcomes, timeouts, slippage, uncertainty, opportunity cost, and capital constraints. Rank eligible signals by estimated net return per unit capital, time, and risk using deterministic tie-breaking. Abstain when the expected edge fails to clear costs.

## 6. Portfolio, risk and capital recycling

- Buy exactly one whole share per entry when the bounded order price and fees fit available settled cash and the remaining subsector, portfolio and risk budgets. Reserve cash atomically before submitting and include outstanding orders. Use whole-share exits and enforce cash-only execution.
- Track settled cash, unsettled proceeds, actual buying power, reservations, equity and realized/unrealized P&L separately. On confirmed exit fills release only permitted capital; immediately eligible for next signal only where account rules allow. Model both T+1 cash settlement and permitted intraday reuse. Do not assume paper buying power equals live. Verify FINRA/broker day-trading rules, transition status and account restrictions before live; do not evade them.
- One open/pending entry per symbol in v1; no pyramiding or averaging down. Proposed initial subsector cap 40% equity and total invested cap 90% (research choices); use correlation/benchmark veto and allow idle cash. All limits include pending entries.
- TP/SL based on weighted actual fill price, not quote or requested limit. Round appropriately to valid tick sizes; estimate executable exit with bid for longs. Model actual fees and costs without double counting spread when using executable prices. Time exit after 5m baseline. Use broker-native protective orders only where verified; otherwise document failure risk of synthetic stops and gate live use accordingly. Handle gap/halts; stop is not guaranteed.
- Halt new entries on loss/drawdown limit, stale feed, disconnect, order state uncertainty, excessive rejects, latency breach, mismatch, calendar uncertainty or manual kill switch. Cancel pending entries, reconcile, and manage exits according to explicit policy. Do not blindly retry orders or liquidate based on stale state. Manual operator intervention if broker unavailable. Persist halt across restart; reset only by explicit safe procedure.
- No new entries in last 15 minutes, start orderly flatten 10 minutes before close (initial configurable policy). Calendar-aware, monitor until flat confirmed; escalate if halted or unable to exit. No overnight holdings intended, not guaranteed.

## 7. Order execution and reliability

Define state machine: CREATED -> RISK_APPROVED -> RESERVED -> SUBMITTING -> ACKNOWLEDGED/WORKING -> PARTIALLY_FILLED -> FILLED; terminal REJECTED/CANCELED/EXPIRED; UNKNOWN/reconciliation path for ambiguous timeouts. Support cancel-pending/replace-pending and fills racing cancellation. Maintain position and child exits from actual cumulative fill quantities. Do not double count duplicates or out-of-order cumulative updates. Use unique durable client order IDs/idempotency if supported, persist intent before submission. Reconcile by broker IDs/client IDs before retries; if unsupported, stop and resolve. Handle partial fills, rejects, cancel/replace, stale orders, order expiry, insufficient buying power and disconnects. Use bounded marketable limit or passive limit entries as experimental policies; avoid unbounded market entries. Exit behavior must prioritize safety while recognizing market/limit trade-offs. Never assume an order filled just because submit returned success.

At startup and reconnection, reconcile account, positions, orders and recent fills, including unknown/manual external activity. Unexpected positions or account mismatch block trading. Recover journal and reservations deterministically. Use rate-limit-aware requests, backoff for safe reads, and separate handling for non-idempotent writes. Track end-to-end quote-to-decision, decision-to-submit, submit-to-ack and fill latency. Initial engineering target p99 local signal processing <1ms on representative workload only if measurable; no promised broker latency. Profile before optimizing. Rust/C++ migration is out of scope until evidence shows a bottleneck.

## 8. Backtesting and paper validation

Event-driven historical replay with identical feature, strategy, risk and portfolio logic. Use point-in-time universe, corporate actions/splits, correct timestamps and session calendar; account for survivorship and selection bias or disclose unavailable data. No look-ahead, no future bar close, no same-tick impossible fills. Warmup only from prior events. Use chronological train/validation/test with walk-forward evaluation and purging/embargo for overlapping labels when appropriate. Freeze parameters before final test. Compare IEX versus SIP independently and matched coverage; do not use SIP-only features for IEX live without testing.

Fill simulator: bid/ask and size, order arrival latency, partial fills, conservative limit queue assumptions (touch is not fill), missed fills, fees, slippage, gaps, halts and cancellation delays. Report optimistic/base/stressed assumptions. Replay realistic symbol subscription rotation and cash settlement. Model account deposits separately from returns. Run strategies in independent $3,000 simulated portfolios using same stream; do not submit four conflicting strategies into one actual paper account. Choose a frozen strategy for Alpaca trial. Compare with buy-and-hold QQQ and cash benchmarks using time-weighted returns; report exposure and volatility differences. Include days with zero trades. Evaluate net P&L, win rate, payoff ratio, profit factor, expectancy, turnover, max drawdown, time in market, fill/reject rate, slippage, latency percentiles, sample size and uncertainty. Sharpe only with appropriate sampling and sufficient data, not annualized from the two-week trial as proof. Use day/block bootstrap or other dependence-aware uncertainty estimates; stress spread and latency, avoid overfitting many parameter variants.

Two-week paper trial on live Alpaca market data: start with a data, order, and reconciliation smoke test. Run the frozen strategy and independent shadow comparators during the remaining market sessions. Exercise failure recovery and report results at the end of the trial. All orders use the Alpaca paper account. Do not change strategy mid-evaluation except safety fixes; mark changes and restart comparable evaluation. Collect all signals, skipped opportunities, decisions, order/fill events and health issues. No minimum P&L requirement for infrastructure trial. Extend validation across different regimes before any live decision. Alpaca paper fills are not real queue/market impact and can differ from IEX signals; report discrepancies.

## 9. Persistence, reports and costs

SQLite tables/migrations for runs, intents, orders, fills, positions, reservations, cash flows, ledger entries, risk decisions, incidents and configuration versions. Append-only audit trail; atomic state transitions; unique constraints for idempotency; deterministic reconciliation. Parquet for market events/features, DuckDB for offline queries. Reports via CLI in Markdown/CSV/JSON, no dashboard. Record actual commissions, regulatory fees, spread/slippage estimates separately; verify current fee schedules rather than hardcode zero. Paid data is not approved; compare historical IEX/SIP results and incremental profit versus current subscription price before considering upgrade. Zero-subscription budget excludes incidental hardware/internet and trading costs.

Accounting: retain tax lots, realized P&L, fees, dates, wash-sale candidates across known transactions, export for CPA. Do not assert tax liability or automatically file returns. Personal federal/California tax treatment is outside strategy logic; configurable illustrative tax reserve only after user/CPA confirmation. No fixed 39.3% tax assumption in production. Annual return objective is net of trading costs, before personal tax; separately report hypothetical after-tax results if requested. Tax-lot accounting cannot see external accounts unless supplied. Paper gains are simulated, not taxable real gains.

## 10. CLI and operations

Proposed commands (implement incrementally, document exact usage):

```bash
uv sync --locked
uv run trader doctor
uv run trader universe refresh --config config/paper.toml
uv run trader data record --config config/paper.toml
uv run trader backtest --config config/backtest.toml --start YYYY-MM-DD --end YYYY-MM-DD
uv run trader paper --config config/paper.toml
uv run trader status
uv run trader reconcile --mode paper
uv run trader halt --reason manual
uv run trader report --run-id RUN_ID --format markdown
uv run trader export --run-id RUN_ID --format csv
```

`doctor` checks configuration, clock, credentials presence (redacted), broker identity, market calendar, data entitlement and writable storage without orders. Status/report operate from persisted state; halt uses safe local control mechanism, not web UI. Live command remains unavailable until gated implementation. Separate paper/live credentials, endpoints, config and databases; fail closed on mismatch; no fallback from paper to live. Secrets via environment/keychain or approved secret manager, least privileges, redacted logs; .env ignored. No secrets in notebooks/reports. Define backup/restore, restart, manual intervention, incident checklist, kill switch and session-close runbook. Structured logs include correlation IDs and timestamps, health counters, queue lag, stale data, order errors. Local alerts/exit codes; no external notification integration initially.

## 11. Delivery backlog and acceptance criteria

| ID | Story / deliverable | Acceptance evidence |
|---|---|---|
| TRD-001 | Bootstrap repository, AGENTS, docs, CI | uv locked install; lint/types/tests green; no frontend; documented commands |
| TRD-002 | Domain contracts, config, clock/calendar | Validated config, invalid limits rejected, DST/half-day tests, deterministic clock |
| TRD-003 | Broker/data capability research | Official dated sources; free feed, rates, orders, fees, account rules; Robinhood unknowns explicitly recorded |
| TRD-004 | Market-data adapter and storage | Paper-authenticated read-only stream smoke test; replay fixtures; stale/disconnect tests |
| TRD-005 | Universe and dynamic subscriptions | Classification provenance; batched scan; <=30 unique symbols; pinned positions and acknowledgments verified |
| TRD-006 | Features/benchmarks | Incremental features match reference computations; warmup/no future data; feed labeling |
| TRD-007 | S0/S1/S2/S3 independent signals | Deterministic fixtures for entry/abstain; no broker dependency; versioned thresholds |
| TRD-008 | Portfolio/risk/reservations | Property tests no negative available budget, no leverage/shorts, limits and cash settlement enforced |
| TRD-009 | Ledger/order state machine | Duplicate/partial/race/timeout fixtures; journal recovery; position/fill conservation |
| TRD-010 | Alpaca paper broker | Explicit paper identity; supported order types; sandbox smoke test opt-in; no live credentials |
| TRD-011 | Reconciliation and kill switch | Restart/disconnect simulations, unknown-order recovery, stale-data halt, close policy |
| TRD-012 | Backtest/fill simulator | No look-ahead; deterministic replay; realistic fill/cost/latency/settlement cases |
| TRD-013 | Research comparison | Same data/frozen configs, chronological splits, cost stress, benchmark and uncertainty report |
| TRD-014 | CLI/observability/reporting | Commands documented, structured metrics, offline reports, no frontend or server |
| TRD-015 | Accounting/export | Ledger reconciles; flow-adjusted returns; fee/tax lot fixtures; wash-sale candidates labeled |
| TRD-016 | Two-week Alpaca paper trial on live market data | Session logs, verified incident handling, summary of paper trade frequency and operational metrics |
| TRD-017 | Extended out-of-sample validation | Predefined protocol across regimes, net edge uncertainty, stress tests and documented go/no-go |
| TRD-018 | Robinhood feasibility/adapter | Official supported interface and account verified; contract tests; no live submits during development |
| TRD-019 | Live readiness review | All gates signed off; explicit user authorization; minimal initial exposure; documented rollback |

Recommended order: 001–003, 004–006, 007–009, 010–011, 012–015, 016–017, 018–019. Research and test fixtures may proceed in parallel. Defer implementation outside the paper trading scope until TRD-016 is complete. S4/ML only after baseline evidence. Update backlog with subtasks, dependencies and actual verification; do not mark stories complete from documentation alone.

## 12. Test matrix and release gates

Unit: indicator arithmetic, tick rounding, sizing, ranking ties, freshness, timeouts, calendars, cost math, accounting. Property: no over-allocation/negative quantity/short position, conservation of fills and cash, duplicates idempotent, monotonic event-state transitions where applicable, stream caps. Integration: fake WebSocket reconnect, subscription ACKs, rate limits, SDK adapters, SQLite crash recovery. Regression: known market sequences, gaps, halts, partial fills, cancel races, unknown submissions, close behavior, stale signals. Performance: representative recorded bursts with bounded memory, queue lag and p50/p95/p99; prioritize correctness. Security: credential scan, dependency audit, paper/live endpoint isolation, kill-switch authorization, malicious/untrusted feed inputs. CI runs offline tests, Ruff, mypy; external tests opt-in. Aim for >=90% coverage of critical risk/execution/ledger paths, but coverage is not a substitute for scenario tests.

**Gate A — software:** deterministic test suite, invariant checks, reconciliation/recovery, no unresolved critical defects, documented operational runbook.

**Gate B — research:** predeclared evaluation, positive net expectancy after realistic costs on untouched out-of-sample data with uncertainty analysis; report drawdown and benchmark comparison. Target 20% annualized is aspirational; do not approve based on extrapolating the two-week trial or choosing the best of many overfit variants. Define sample size and quantitative acceptance thresholds before final evaluation; if evidence insufficient, remain paper-only.

**Gate C — paper:** complete two weeks on live Alpaca market data with simulated orders. Require no unexplained orders, state drift, or safety violations. Measure latency, model execution costs conservatively, and document simulator limitations.

**Gate D — live:** broker/API/terms/account/market data rights and current rules independently confirmed; no leverage; actual buying power and supported protective exits verified; tax considerations reviewed separately; explicit user approval for broker, mode and initial allocation; production secrets segregated. Begin with minimal separately approved exposure, not full $1,000; manual supervision and halt available. No automatic scaling from paper results. Any critical issue returns to paper.

## 13. Codex skills and references

Use installed official skill names only after checking the current catalog. Suggested official skills where available: security-best-practices, security-threat-model, jupyter-notebook, gh-fix-ci, gh-address-comments; use built-in planning if create-plan unavailable. Create a small set of repo-scoped custom skills via skill-creator under `.agents/skills/`: quantitative-trading (signals/calibration), backtesting-validation (bias/fills), market-data-engineering (feeds/rotation), trading-risk-management (invariants), broker-integration (state/recovery), backend-testing-performance (async/testing/profiling), production-reliability (operations/security). These are proposed custom names, not assumed marketplace entries. Keep global invariants in AGENTS.md, detailed procedures in skills; avoid duplication. Skill creation must not block core implementation unnecessarily.

Starting official references (verify current pages and record checked dates in BROKER_CAPABILITIES.md):
- https://docs.alpaca.markets/us/docs/about-market-data-api
- https://docs.alpaca.markets/us/docs/streaming-market-data
- https://docs.alpaca.markets/us/docs/paper-trading
- https://docs.alpaca.markets/us/docs/trading-api
- https://alpaca.markets/sdks/python/
- https://robinhood.com/us/en/support/
- https://www.finra.org/rules-guidance
- https://www.sec.gov/
- https://github.com/openai/skills
- https://www.irs.gov/publications/p550

## 14. Open decisions and assumptions

- Project/repository name not chosen; use `trading-engine` provisionally.
- 20% target interpreted as after trading costs, before personal tax; user may later specify after-tax target.
- Exact tech classification source, universe thresholds, signal weights, position/subsector caps, timeouts, and evaluation sample requirements need research/validation. No invented current stock classifications.
- Current Alpaca limits/entitlements and cross-broker data usage rights, Robinhood supported official automation interface, fractional orders/protective orders and intraday reuse are unverified in this handoff. TRD-003 is mandatory.
- The two-week paper trial is an operational milestone. Production trading requires the separate live gate and explicit authorization. No actual trading or application tests have occurred through this handoff.
- Assess the after-cost edge on free IEX data before paying for data or risking capital. Allow the strategy to abstain when expected returns fail to clear costs.

## 15. First Codex task

Read this file and inspect the repo. Produce a concise implementation plan with story dependencies and external verification needs. Create/update AGENTS.md, the requirements/architecture/backlog and capability matrix. Then implement TRD-001 and TRD-002 with offline tests and evidence, unless existing work supersedes them. Do not place real orders, install paid services, request secrets in chat, build a frontend, or declare the strategy profitable. End with files changed, commands actually run, results, blockers and next story.
