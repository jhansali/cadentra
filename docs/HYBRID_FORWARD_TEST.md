# Hybrid paper trading

## Continuous VM operation

After a completed trial, back up the SQLite ledger with SQLite's backup API.
The VM unit runs `python -m trading_engine.hybrid_forward continuous` against
the same ledger. It requires the original account, a flat completed trial and
a successful preflight for the first transition. It records `paper_resumed`
once and preserves exact cash, prior deposits, decisions and event history.
The original `end` remains the trial and NY shadow cutoff. With `continuous`
true there is no automatic trading cutoff. The $2,000 virtual deposits continue
on the first of each month at midnight UTC. Restart with the same directory
to recover pending orders or positions. Check `status` and the service journal.
Renew demo credentials when required. Before a planned shutdown, confirm
the slot is empty and the practice account has no open orders or positions.

## Initial two-week trial

## Trial settings

- Start with one shared $3,000 simulated account. Credit $2,000 of simulated cash on the first calendar day of each month after launch if it falls inside the trial.
- Start the 14-calendar-day clock at a recorded prospective UTC timestamp after the account and feeds pass preflight. Use historical data to warm the two strategy histories and the 60-day ranking through that timestamp.
- Compare time-weighted returns over the 60 completed UTC days for Claude's shorts and one-position Gemini. Reserve Claude's scheduled window when it leads and its safety switch allows that window. Use first available on a tie or when Gemini leads.
- One open position across the entire hybrid. A pending entry also owns the slot. Release it only after its entry is confirmed canceled or its open position is confirmed closed. A change in priority applies to the next entry.
- Keep the sizing, safety switch, stops, timed exits, and modeled cost assumptions from the [60-day replay](../runs/claude-gemini-recent-priority/assumptions.json). Record broker practice charges and model costs in the execution log.

## What to set up

1. Use a dedicated USD OANDA v20 practice account for Claude's EUR/USD and USD/JPY shorts. Leave it free of other positions and orders. [OANDA demo account](https://help.oanda.com/us/en/faqs/open-demo-account.htm)
2. From the OANDA demo Hub, open **Trading Tools → OANDA API → Generate**. Fill in `OANDA_PRACTICE_ACCOUNT_ID` and `OANDA_PRACTICE_TOKEN` in the local `.env.oanda` file. Copy the token when it appears and keep the values local. [OANDA API user guide](https://help.oanda.com/us/en/faqs/api-user-guide.htm)
3. Check the practice account using the read-only command below. The virtual trade sizes for both strategies must come from the shared $3,000 ledger, even if the OANDA demo shows a different virtual cash balance.

```sh
cd /Users/jillhansalia/cadentra
.venv/bin/python -m trading_engine.forex_practice check-account
```

## Forward runner

The Python runner sends Claude's short orders only to OANDA practice. Gemini's US500, JP225 and XAUUSD fills use the bid and ask from a read-only JForex SDK demo session. The SDK runs headlessly with Java and Maven. Fill in `DUKASCOPY_DEMO_USER` and `DUKASCOPY_DEMO_PASSWORD` in `.env.dukascopy`. [OANDA practice URLs](https://developer.oanda.com/rest-live-v20/development-guide/) · [Dukascopy real-time SDK](https://wiki.dukascopy.com/en/development/get-started-api/use-jforex-sdk/sdk-client)

The bridge and trial runner are separate long-running processes. From the repository root, start the bridge in its own Terminal if it is not already running.

```sh
caffeinate -i .venv/bin/python -m trading_engine.hybrid_forward feed
```

Run the combined preflight before launch. It checks the practice account, fresh bid and ask for all three Gemini instruments, and both ranking histories through the preceding UTC date.

```sh
.venv/bin/python -m trading_engine.hybrid_forward check
```

Once the check passes, launch the 14-day trial in a second Terminal. This command places **practice orders** for Claude at its next eligible windows.

```sh
caffeinate -i .venv/bin/python -m trading_engine.hybrid_forward run
```

Check the trial from a separate Terminal with `.venv/bin/python -m trading_engine.hybrid_forward status`. The SQLite ledger and bridge logs live in `runs/hybrid-forward/`. Keep the Mac running and network access available. To resume, reuse the same directory and run the interrupted command. A practice entry with an uncertain response retains the slot on restart. If the broker has no record of the order, the runner waits until its scheduled exit and checks for a flat, unchanged account and matching transaction history before releasing the slot. A Gemini position through a bridge interruption is closed at the next fresh bid and tagged as a connection-gap exit. Leave the dedicated practice account free of manual orders while the runner operates.

For the initial history gap the runner uses the published Dukascopy archive if the SDK candle backfill is delayed. The installed fallback lives in `runs/hybrid-forward/history-tools`. To install the fallback in a fresh checkout, run `npm install --prefix runs/hybrid-forward/history-tools --ignore-scripts --save-exact dukascopy-node@1.52.0`.

Gemini uses actionable demo quotes during the first two minutes of the UTC date for entries. Claude uses the first eligible fresh practice quote within 45 seconds of its scheduled entry and attaches a stop to each order. Late or incomplete inputs can result in a skipped trade. At the 14-day cutoff the runner stops opening positions and closes any remaining trade when it can confirm the exit. The broker practice fills and local simulated fills provide two different kinds of execution evidence.

## Parallel New York candle test

The Gemini shadow rebuilds its standalone score over the last 60 completed calendar days with candles ending at 5 p.m. America/New_York. The existing UTC trial provides the control. The shadow has a separate $3,000 simulated balance, credits $2,000 monthly under the same deposit rule, and holds at most one position. It replays completed sessions from the original daily model, using the modeled spread, commission, financing and stops. Compare the shadow report with the UTC trial separately from Claude's practice fills. The replay records Gemini candidates and modeled prices. Actual bid/ask fills and the 60-day hybrid arbitration are outside this Gemini-only comparison.

Build a seed from the recent contest reconstruction and run a score check from the repository root.

```sh
.venv/bin/python -m trading_engine.gemini_ny_shadow --import-seed /path/to/rebuilt-data
.venv/bin/python -m trading_engine.gemini_ny_shadow
```

The seed and downloaded Dukascopy minute files live under `runs/gemini-ny-shadow/`. The archive can publish after the New York close. The shadow waits for the completed UTC source file and checks late-session coverage before scoring a session. It records the latest verified scoring date and the missing archive date when input is late.

To run it beside the trial on the VM, install and start `deploy/systemd/cadentra-gemini-ny-shadow.service` after copying the seed CSV into the same run directory owned by the VM's `cadentra` account. The service reads the control trial's cutoff from its SQLite snapshot and writes the separate shadow score and paper results to `runs/gemini-ny-shadow/latest.json`. The first full session after activation begins the prospective replay.
