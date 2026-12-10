---
name: market-data-engineering
description: Build or verify Alpaca equity market-data ingestion, live streams, historical backfills, data normalization, market calendars, and point-in-time datasets. Use for feed quality, provenance, gaps, and corporate actions.
---

# Market Data Engineering

## Activation

Use for subscriptions, historical requests, trade/quote/bar normalization, time and symbol conventions, corporate actions, or data-quality gating.

## Engineering best practices

- Use Alpaca for equity market data. Select and record the exact feed, entitlement, session coverage, and delays. Treat IEX, SIP, and delayed data as different inputs. Obtain explicit configuration for any alternate feed and preserve its provenance.
- Preserve provider event time, receive or availability time, feed, symbol or stable asset identity, provider IDs where available, and revision provenance. Preserve timestamp precision and deterministic tie ordering. Use exchange calendars for sessions, holidays, and early closes, and consume trading status for halts.
- Separate raw executable prices from adjusted research views. Record adjustment settings and corporate-action availability. Treat Alpaca `asof` as symbol mapping, and establish point-in-time universe membership and revision availability independently.

## Implementation guidelines

- Subscribe with verified authentication and subscription acknowledgement. Detect stale streams or gaps using the provider contract, session and instrument expectations, and local queue age. An open socket or a quiet symbol alone cannot establish feed health.
- On reconnect, fetch an overlapping paginated backfill from the same feed where available. Reconcile it with buffered stream events using source-scoped identities and revision rules. Account for the possibility that REST returns a different aggregation or lacks the original availability history. Keep affected consumers gated until continuity is verified or the missing interval is explicitly handled.
- Handle late trades, updated bars, corrections and cancels as versioned facts. Define when bar values become usable and how revisions affect later decisions. Flag missing intervals explicitly and retain the exact input view used before a revision.

## Common failure modes

- Treating IEX quotes as consolidated market quotes, silently switching to delayed data, or joining historical and live bars without matching feed, session, and adjustment settings.
- Forward-filling a gap into a trade signal, reusing a ticker across distinct securities, or replaying a revised bar as if its final value was known at first publication.

## Testing and verification

- Test paginated history, stream re-authentication, overlap duplicates, late bars, out-of-order updates, corrections, and missing data. Use fixtures for split, symbol rename, early close, and daylight-saving transitions.
- Replay what was visible at a historical cutoff and compare with the recorded live consumer view. Verify feed mismatches, stale data, or unresolved gaps block affected decisions.

## Acceptance criteria

- Downstream consumers can trace usable values to a feed, data revision, and availability time. Recovery avoids duplicate effects and exposes unavailable history. Point-in-time fixtures reproduce the information available at decision time.

## Official documentation

- [Alpaca stock streams and corrections](https://docs.alpaca.markets/us/docs/real-time-stock-pricing-data) and [market data entitlements](https://docs.alpaca.markets/us/docs/about-market-data-api)
- [Alpaca historical bars](https://docs.alpaca.markets/us/reference/stockbars) and [corporate actions](https://docs.alpaca.markets/us/reference/corporateactions-1)
- [NYSE trading hours and calendars](https://www.nyse.com/trade/hours-calendars)
