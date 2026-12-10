# Shorts-only forex paper trial

## Strategy

- Short USD/JPY at 09:55 Tokyo time and close at 10:30. The schedule is the 5th, 10th, 15th, 20th, 25th and 30th, with weekend dates moved to the preceding Friday. The stop is 0.5% above the prior completed M5 midpoint close.
- Short EUR/USD each weekday at 09:00 London local time and close at 13:00. London daylight saving follows the local clock. The stop is 1% above the prior completed M5 midpoint close.
- Gate each rule on the last 140 USD/JPY or 500 EUR/USD hypothetical signal outcomes. Score clock exits after spread and commission, including signals skipped by the gate. Each score becomes eligible only after its clock exit. Require the 12 preceding five-minute bars and at least 600 completed bars of history.
- Start the trial at $1,500 virtual equity and add $1,500 virtual funds monthly. Original target sizes are approximately 7.19× equity for USD/JPY and 6.47× for EUR/USD. Use whole units and the lower of the account's current order limit and the 10 million unit replay limit. Check the account's available margin and prevent overlapping positions. For continuity with research, log the modeled $3.50 commission for the round trip per 100,000 units alongside actual demo charges.

[Research replay](/Users/jillhansalia/cadentra/trading_engine/forex_clock.py) · [Research margin comparison](/Users/jillhansalia/cadentra/trading_engine/forex_margin.py)

## Account and history checks

Use a dedicated USD OANDA v20 practice account. Generate its practice token in the OANDA Hub and set the empty values in `.env.oanda`. The file is covered by the repository's secret-file ignore rule. The current command checks the demo account and instrument limits through read-only requests.

```sh
cd /Users/jillhansalia/cadentra
.venv/bin/python -m trading_engine.forex_practice check-account
```

Rebuild the initial gate history from the same prices used for the research run. Resume the hypothetical signal record with fresh completed bid/ask bars through each new decision's cutoff. Begin the forward comparison at a prospective timestamp after account and feed verification.

```sh
.venv/bin/python -m trading_engine.forex_practice seed \
  --output runs/forex-practice/safety-switch-seed.json
```

The repository currently supports account checks and the historical seed. Automated orders, protective stops, timed closing and restart reconciliation require a practice execution adapter and an account test before an automated trial starts. Record intended and actual order times, sizes, fills, stop versus clock exits, spreads, commissions, and broker rejects. [OANDA practice setup](https://help.oanda.com/us/en/faqs/open-demo-account.htm) · [OANDA practice API](https://developer.oanda.com/rest-live-v20/development-guide/)

## Benchmark

Start an unleveraged SPY benchmark on the same prospective date. Track State Street's daily fund NAV with distributions reinvested and apply the same virtual deposits. Compare cumulative time-weighted returns and drawdown at a common daily cutoff. Record the first pricing date, any weekend alignment and every contribution. Calculate a separate measure for forex execution costs using practice fills and actual broker charges. [SPY NAV and distributions](https://www.ssga.com/us/en/individual/etfs/state-street-spdr-sp-500-etf-trust-spy)
