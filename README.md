# Cadentra

Cadentra runs the 60-day priority hybrid for Claude's forex shorts and Gemini's daily strategy.
Gemini uses daily bid candles ending at 5 p.m. New York time. The paper runner checks fresh quotes at the 6 p.m. reopen. Historical replays and the rolling score use the same session labels. The New York seed is a local data file and is excluded from Git. See the [setup and migration notes](docs/HYBRID_FORWARD_TEST.md#new-york-session-setup).
Install Python dependencies with `python3.12 -m pip install -r requirements.txt`.
See the [hybrid paper trial guide](docs/HYBRID_FORWARD_TEST.md) for account checks, market data and launch.

## Archived equity research

The commands below refer to the equity research code preserved in Git at `c0bb072`.
The downloaded data, run outputs, and reports remain available locally.

The first milestone is the S0 fixed-target momentum backtest. It runs offline against historical quotes downloaded with read-only Alpaca requests. Paper execution follows the backtest milestone. See [handoff.md](handoff.md) for the rollout and scope.

The December 1–7 bidirectional scalping research has separate commands and results. [Historical SIP data](docs/HISTORICAL_DATA.md) · [Backtest methodology](docs/BACKTESTING_METHODOLOGY.md) · [Measured results](reports/BACKTEST_RESULTS.md)

## Verify credentials and acquire quotes

Use Python 3.12 or newer from the project root. The historical downloader reads `APCA_API_KEY_ID` and `APCA_API_SECRET_KEY` from the local `.env` file, with environment variables available when the corresponding entries are absent. It authenticates to the fixed Alpaca paper host and requests US equity quotes from Alpaca's data host.

```sh
python3.12 -m trading_engine.alpaca_history
python3.12 -m trading_engine.alpaca_history --start 2026-11-23 --end 2026-12-01 \
  --opening-minutes 35 --symbols AMD CSCO INTC MU QCOM --feed iex \
  --output data/baseline-iex-opening-2026-11
```

The downloader records the exchange calendar, settlement dates, feed, symbols, quote condition counts, and a SHA-256 digest for each quote file. Omit `--opening-minutes` for a full-session download. IEX is a single-venue feed. The fixed research basket is a convenience sample of Nasdaq technology listings and does not reconstruct point-in-time index membership. [Alpaca historical quotes](https://docs.alpaca.markets/us/reference/stockquotes-1) · [Alpaca calendar](https://docs.alpaca.markets/us/v1.4.2/reference/getcalendar-1)

## Run the frozen S0 baseline

```sh
python3.12 -m trading_engine.research data/baseline-iex-opening-2026-11/manifest.json \
  --holdout-start 2026-11-25 --output runs/s0-one-share-iex-opening-2026-11.json
python3.12 -m unittest discover -s tests -v
```

- Entry requires at least 5 basis points of positive 60-second midpoint momentum, spread of at most 3 basis points, price of at least $10, and at least 10 displayed shares on each side. S0 buys exactly one whole share per entry. Each order must fit the available settled cash after fee reservations and the remaining sector and portfolio exposure budgets. The simulation starts with $3,000 and includes the handoff's position count, daily-loss, and drawdown limits.
- The executable bid triggers a take profit at +0.10% or a stop at −0.05% from actual entry fill VWAP. The holding limit is five minutes. New entries stop 15 minutes before close and flattening begins 10 minutes before close. For opening windows, the cutoffs apply to the research window end. Positions lacking an eligible exit are flagged and end that replay.
- Base fills require a subsequent quote after modeled order arrival. They cross the observed spread with 1 basis point of additional adverse slippage, 250 ms of order latency, 50 ms of feed delay and up to 10% of displayed shares. Stress uses 3 basis points, 750 ms, 100 ms, and 5% respectively. Prices beyond the order limit do not fill. Identical displayed size at the same price does not replenish capacity during a continuous quote level.
- The fee model applies the November 17 Alpaca retail US equity schedule and rounds each fee type daily at the account level. The replay checks the supported date window and accounts for fees once. Slippage and spread are already embedded in fill prices and are reported separately for attribution. [Alpaca brokerage fee schedule](https://files.alpaca.markets/disclosures/library/BrokFeeSched.pdf)

Development and holdout runs start with independent $3,000 balances and use the same frozen rules. The report contains both cost scenarios, fills, terminal orders, cash and equity, fees, drawdown, and the QQQ midpoint and idle cash benchmarks. A fixed-basket opening-window run is an initial research sample. Evaluate a wider point-in-time sample across full sessions and market regimes before drawing conclusions about the strategy's edge.

## Expanded full-session run

The full-session comparison uses the original five stocks plus AKAM, FTNT, GEN, ON, and SMCI. It uses the exchange's actual close, including the November 27 early close, and starts the holdout on November 30. The S0-v2 replay uses the same quote snapshot, signal, exits, fees, and execution-cost profiles as the S0-v1 full-session run. The original run used a 10% per-position cap.

```sh
python3.12 -m trading_engine.alpaca_history --start 2026-11-25 --end 2026-12-02 \
  --symbols AKAM AMD CSCO FTNT GEN INTC MU ON QCOM SMCI --feed iex --workers 10 \
  --output data/baseline-iex-full-2026-12
python3.12 -m trading_engine.research data/baseline-iex-full-2026-12/manifest.json \
  --holdout-start 2026-11-30 --replay-workers 4 --output runs/s0-one-share-iex-full-2026-12.json
```

The downloader checkpoints completed symbol streams. The replay checks their digests and merges full-session equity quotes chronologically. For QQQ, which S0 uses only as a benchmark, the downloader reads the first and last 30 seconds and requires usable quotes at both edges. Use the existing manifest to replay a completed download.

## SIP replay with the entry cost gate

```sh
python3.12 -m trading_engine.research data/baseline-sip-full-2026-12/manifest.json \
  --holdout-start 2026-11-30 --replay-workers 2 --cost-gate \
  --output runs/s0-one-share-sip-full-2026-12-cost-gated-10bp-5bp-3000.json
```

S0-v4 estimates gross gain from the average entry-to-exit midpoint return of completed ungated trades in the development period, using the same exits as the gated run. It uses three entry momentum bands (5 to below 10, 10 to below 20, and 20 or more basis points) and needs five completed trades in a band before using its estimate. Each cost scenario trains on its own fills. Development decisions can use only prior sessions. Holdout forecasts stay fixed at the end of development.

An otherwise eligible one-share buy passes only when its forecast exceeds estimated round-trip costs. The estimate uses the greater of the current spread plus both modeled slippage legs and the mean spread plus slippage observed in that band's development trades. It also includes the estimated fees for a stand-alone round trip. Actual backtest fills and daily fee aggregation follow the existing cost models. The report records forecasts, skipped quote-level candidates, and the estimates for every submitted buy.

To repeat a completed replay, choose a fresh `--output` filename. To compare against the same exits with the gate disabled, omit `--cost-gate` and use a separate output file.

## Run the S1 late-day relative-strength backtest

At 30 minutes after the exchange opens, S1 ranks stocks by their return since the first valid opening quote minus QQQ's return. QQQ must be up and the leader must be ahead of QQQ. At 30 minutes before the actual close, including early closes, S1 attempts at most one buy if that leader is still ahead. It uses quotes available at each cutoff and skips a decision when required quotes are stale or missing. Ties go to the first symbol alphabetically.

S1-v2 also requires the leader's midpoint to be strictly higher than it was one minute before entry. For the one-minute reference, use the last valid quote available at that cutoff, no more than five seconds old. Missing, stale, flat, and falling quotes block the buy. The replay starts with $3,000, trades one whole share at a time, and reuses S0's execution costs, settled-cash and exposure checks.

The default `--s1-exit target-stop` starts a sell when the bid is at least +0.20% or at most −0.15% from the actual buy fill. `--s1-exit original-stop` keeps the −0.05% stop and omits the profit target. Both profiles start flattening ten minutes before the actual close and honor risk halts. The target and stop trigger sell orders whose fills depend on subsequent quotes and liquidity.

```sh
(
  cd /Users/jillhansalia/cadentra || exit 1
  set -o pipefail
  mkdir -p runs || exit 1

  run_id=$(date +%Y%m%d-%H%M%S)
  data_dir=data/s1-sip-2026-11-17-to-20
  manifest="$data_dir/manifest.json"
  qqq="$data_dir/s1-qqq-sip.json"

  python3.12 -m unittest discover -s tests -v \
    2>&1 | tee "runs/s1-v2-tests-${run_id}.log" || exit 1

  if [[ ! -f "$manifest" ]]; then
    python3.12 -m trading_engine.alpaca_history \
      --start 2026-11-17 --end 2026-11-20 \
      --symbols AKAM AMD CSCO FTNT GEN INTC MU ON QCOM SMCI \
      --feed sip --workers 6 --output "$data_dir" \
      2>&1 | tee "runs/s1-v2-download-${run_id}.log" || exit 1
  fi

  python3.12 -m trading_engine.s1_data "$manifest" --output "$qqq" \
    2>&1 | tee "runs/s1-v2-qqq-${run_id}.log" || exit 1

  for exits in target-stop original-stop; do
    prefix="runs/s1-v2-${exits}-${run_id}"
    python3.12 -m trading_engine.research "$manifest" \
      --strategy s1 --s1-exit "$exits" --s1-benchmark "$qqq" \
      --holdout-start 2026-11-19 --replay-workers 4 \
      --output "${prefix}.json" 2>&1 | tee "${prefix}.log" || exit 1
  done
  echo "Run ID: $run_id"
)
```

The November 17–20 sessions are unused in the earlier replays. November 19–20 are the holdout. The preparation command fetches two short QQQ SIP windows per session and reuses a validated supplemental file on subsequent runs. The report records each session's entry reason, the one-minute return when evaluated, and spread, slippage, fees, and price movement.

For a separate cost-gated replay, add `--cost-gate` and use fresh output and log filenames. S1 pools completed, ungated development trades for its forecast and requires five before it will submit an order. The two development sessions here can produce at most two trades, so both gated profiles would sit out. The commands above include modeled execution costs on every fill.

### Repeat with $100 fractional entries

`--s1-fractional` sizes each S1 entry by dividing $100 by its buy limit and rounding down to nine decimal places. $100 is the maximum fill value before fees. A better fill price or a partial fill can leave the position smaller. The same spread, slippage, latency, and fees apply to the filled quantity. Cash checks reserve fees separately. The historical simulation uses SIP quotes for fractional fills and assumes the fixed basket is eligible for fractional trading.

```zsh
(
  cd /Users/jillhansalia/cadentra || exit 1
  set -e
  set -o pipefail
  mkdir -p runs

  run_id=$(date +%Y%m%d-%H%M%S)
  data_dir=data/s1-sip-2026-11-17-to-20
  prefix="runs/s1-fractional-100-${run_id}"

  python3.12 -m unittest discover -s tests -v \
    2>&1 | tee "${prefix}-tests.log"

  python3.12 -m trading_engine.research "$data_dir/manifest.json" \
    --strategy s1 --s1-exit target-stop --s1-fractional \
    --s1-benchmark "$data_dir/s1-qqq-sip.json" \
    --holdout-start 2026-11-19 --replay-workers 4 \
    --output "${prefix}.json" 2>&1 | tee "${prefix}.log"

  echo "Run ID: $run_id"
)
```

## Test the late-day rebound

The rebound replay checks once per session, 30 minutes before the actual close. QQQ must be below its opening midpoint and above its midpoint one minute earlier. A stock must be above the highest midpoint in the five full minutes preceding that final minute, with valid reference quotes in every minute and a fresh, eligible quote at entry. If several stocks qualify, choose the largest percentage breakout and break ties alphabetically.

The strategy uses the $100 fractional sizing, +0.20% target, −0.15% stop, and shared S1 costs. Each result reports net P&L against $0 from staying in cash on the same QQQ-down sessions. The three batches below cover 11 previously saved SIP sessions. Each development and holdout window starts with $3,000.

```zsh
(
  cd /Users/jillhansalia/cadentra || exit 1
  set -e
  set -o pipefail
  mkdir -p runs
  run_id=$(date +%Y%m%d-%H%M%S)

  python3.12 -m unittest discover -s tests -v \
    2>&1 | tee "runs/rebound-tests-${run_id}.log"

  run_batch() {
    local data_dir="$1" holdout="$2" label="$3"
    local qqq="$data_dir/rebound-qqq-sip.json"
    local prefix="runs/rebound-${label}-${run_id}"

    python3.12 -m trading_engine.s1_data "$data_dir/manifest.json" \
      --rebound --output "$qqq" 2>&1 | tee "${prefix}-qqq.log"

    python3.12 -m trading_engine.research "$data_dir/manifest.json" \
      --strategy rebound --benchmark "$qqq" \
      --holdout-start "$holdout" --replay-workers 4 \
      --output "${prefix}.json" 2>&1 | tee "${prefix}.log"
  }

  run_batch data/s1-sip-2026-11-17-to-20 2026-11-19 nov17-20
  run_batch data/s1-sip-2026-11-23-to-24 2026-11-24 nov23-24
  run_batch data/baseline-sip-full-2026-12 2026-11-30 nov25-dec02
  echo "Run ID: $run_id"
)
```

### Scan for rebounds throughout the session

Adding `--rebound-scan` starts checks 30 minutes after the open and repeats every 30 minutes, ending no later than 30 minutes before the actual close. A regular session checks from 10:00 a.m. to 3:30 p.m. ET. At each check the strategy uses the corresponding one-minute QQQ rebound and five-minute stock reference. It attempts at most one buy per session, even if the order expires without a fill. The sizing, costs, target, and stop are the same as the single-check run.

```zsh
(
  cd /Users/jillhansalia/cadentra || exit 1
  set -e
  set -o pipefail
  mkdir -p runs
  run_id=$(date +%Y%m%d-%H%M%S)

  python3.12 -m unittest discover -s tests -v \
    2>&1 | tee "runs/rebound-scan-tests-${run_id}.log"

  run_batch() {
    local data_dir="$1" holdout="$2" label="$3"
    local qqq="$data_dir/rebound-scan-qqq-sip.json"
    local prefix="runs/rebound-scan-${label}-${run_id}"

    python3.12 -m trading_engine.s1_data "$data_dir/manifest.json" \
      --rebound-scan --output "$qqq" 2>&1 | tee "${prefix}-qqq.log"

    python3.12 -m trading_engine.research "$data_dir/manifest.json" \
      --strategy rebound --rebound-scan --benchmark "$qqq" \
      --holdout-start "$holdout" --replay-workers 4 \
      --output "${prefix}.json" 2>&1 | tee "${prefix}.log"
  }

  run_batch data/s1-sip-2026-11-17-to-20 2026-11-19 nov17-20
  run_batch data/s1-sip-2026-11-23-to-24 2026-11-24 nov23-24
  run_batch data/baseline-sip-full-2026-12 2026-11-30 nov25-dec02
  echo "Run ID: $run_id"
)
```

The report records each scheduled check. It counts a session as QQQ-down when QQQ is below its opening midpoint at any check. The single-check report measures the regime only at the late-day check.

For a higher trade-count comparison, reuse each batch's saved `rebound-scan-qqq-sip.json` and add `--rebound-max-entries 3` to the research command. Give the new reports distinct output filenames. The run still permits only one open position and starts each buy at a scheduled check. Each candidate that reaches submission counts toward the daily limit, including an order that fails the cash check or expires without a fill.

### Compare the 30-stock basket

The fixed December 2, 2026 basket retains the ten original stocks and adds twenty Nasdaq-listed technology stocks across multiple subsectors. QQQ remains the benchmark outside the thirty candidates. The replay still checks each candidate's spread, displayed size, and quote freshness before an entry. This is a fixed research basket. Its current listings were checked with Nasdaq, and its historical fractional eligibility remains an assumption of the replay. [Nasdaq listed securities directory](https://www.nasdaqtrader.com/dynamic/symdir/nasdaqlisted.txt)

Compare the ten- and thirty-stock replays on the same sessions with the same entry, sizing, exit, and cost settings.

```text
AAPL ADBE ADI AKAM AMAT AMD AVGO CDNS CRWD CSCO DDOG FTNT GEN INTC INTU
KLAC LRCX MRVL MSFT MU NVDA ON PANW PLTR QCOM SMCI SNPS TXN WDC ZS
```

The command below adds only the twenty new symbols to each saved session. The expanded manifest references the verified original stock and benchmark-edge files alongside the new stock files. The QQQ supplement covers the 15-minute decision grid. The grid retains the first check 30 minutes after open and the final cutoff 30 minutes before the actual close.

```zsh
(
  cd /Users/jillhansalia/cadentra || exit 1
  set -e
  set -o pipefail
  mkdir -p runs
  run_id=$(date +%Y%m%d-%H%M%S)
  new_stocks=(AAPL ADBE ADI AMAT AVGO CDNS CRWD DDOG INTU KLAC
              LRCX MRVL MSFT NVDA PANW PLTR SNPS TXN WDC ZS)

  python3.12 -m unittest discover -s tests -v \
    2>&1 | tee "runs/rebound-30stock-15min-tests-${run_id}.log"

  run_batch() {
    local saved="$1" holdout="$2" label="$3"
    local expanded="data/rebound-30-sip-${label}"
    local prefix="runs/rebound-30stock-15min-${label}-${run_id}"

    if [[ ! -f "$expanded/manifest.json" ]]; then
      python3.12 -m trading_engine.alpaca_history \
        --extend-manifest "$saved/manifest.json" --symbols "${new_stocks[@]}" \
        --feed sip --workers 6 --output "$expanded" \
        2>&1 | tee "${prefix}-download.log"
    fi

    python3.12 -m trading_engine.s1_data "$expanded/manifest.json" \
      --rebound-scan --rebound-scan-minutes 15 --output "$expanded/rebound-15min-qqq-sip.json" \
      2>&1 | tee "${prefix}-qqq.log"

    python3.12 -m trading_engine.research "$expanded/manifest.json" \
      --strategy rebound --rebound-scan --rebound-scan-minutes 15 --rebound-max-entries 3 \
      --benchmark "$expanded/rebound-15min-qqq-sip.json" --holdout-start "$holdout" \
      --replay-workers 4 --output "${prefix}.json" 2>&1 | tee "${prefix}.log"
  }

  run_batch data/s1-sip-2026-11-17-to-20 2026-11-19 nov17-20
  run_batch data/s1-sip-2026-11-23-to-24 2026-11-24 nov23-24
  run_batch data/baseline-sip-full-2026-12 2026-11-30 nov25-dec02
  echo "Run ID: $run_id"
)
```

## Test the up-market VWAP pullback

The replay uses the same 30 stocks, 15-minute checks, and three-attempt cap as the expanded rebound run. It checks that QQQ is above its opening midpoint and the stock is outperforming QQQ since the open. At the prior minute's check, the stock midpoint must be below its session VWAP. At entry, the midpoint must have risen and be above its session VWAP. When multiple stocks qualify, choose the greatest outperformance and break ties alphabetically.

VWAP is estimated by weighting Alpaca's SIP minute-bar VWAPs by published bar volume. Each bar becomes usable 60 seconds after it closes. A gap in the minute bars blocks the signal for that stock when the requested VWAP includes the gap. The quote replay keeps $100 fractional sizing, one position at a time, the +0.20% target, the −0.15% stop, and the existing fill and fee assumptions. [Alpaca historical bars](https://docs.alpaca.markets/us/reference/stockbars)

```zsh
(
  cd /Users/jillhansalia/cadentra || exit 1
  set -e
  set -o pipefail
  mkdir -p runs
  run_id=$(date +%Y%m%d-%H%M%S)

  python3.12 -m unittest discover -s tests -v \
    2>&1 | tee "runs/vwap-pullback-tests-${run_id}.log"

  run_batch() {
    local label="$1" holdout="$2"
    local data_dir="data/rebound-30-sip-${label}"
    local prefix="runs/vwap-pullback-${label}-${run_id}"

    python3.12 -m trading_engine.vwap_data "$data_dir/manifest.json" \
      --output "$data_dir/vwap-minute-bars.json" \
      2>&1 | tee "${prefix}-bars.log"

    python3.12 -m trading_engine.research "$data_dir/manifest.json" \
      --strategy vwap-pullback --benchmark "$data_dir/rebound-15min-qqq-sip.json" \
      --vwap-bars "$data_dir/vwap-minute-bars.json" --holdout-start "$holdout" \
      --replay-workers 4 --output "${prefix}.json" 2>&1 | tee "${prefix}.log"
  }

  run_batch nov17-20 2026-11-19
  run_batch nov23-24 2026-11-24
  run_batch nov25-dec02 2026-11-30
  echo "Run ID: $run_id"
)
```

## Test the AAPL-only dip

The replay checks AAPL once per minute from 30 minutes after the regular open until 30 minutes before the actual close. Arm a dip when AAPL is at least $0.30 below the high of its previous five completed quote minutes and below its session VWAP. Within five minutes, require a recovery of at least $0.10 from the dip low and a move above VWAP. The same eligibility checks and cost scenarios apply.

Each eligible buy is sized to available funds, up to $3,000 at the buy limit, with room reserved for fees. The AAPL test permits up to 100% of cash-funded equity in one position. A confirmed simulated sell adds reusable proceeds, while the ledger tracks settlement separately. After the buy fills or its remainder goes terminal, the replay places a sell limit at the average entry fill plus $0.50 per share, rounded up to the cent. The −0.15% stop, risk halts, and end-of-session flatten can replace that target.

For a 40¢ stop comparison, add `--aapl-stop-per-share 0.40` to the research command and use a distinct output prefix. This variant triggers an exit when the executable bid falls at least $0.40 below the average buy fill. The exit still follows the same simulated order, liquidity, and slippage rules.

```zsh
(
  cd /Users/jillhansalia/cadentra || exit 1
  set -e
  set -o pipefail
  mkdir -p runs
  run_id=$(date +%Y%m%d-%H%M%S)

  python3.12 -m unittest discover -s tests -v \
    2>&1 | tee "runs/aapl-dip-tests-${run_id}.log"

  run_batch() {
    local label="$1" holdout="$2"
    local data_dir="data/rebound-30-sip-${label}"
    local prefix="runs/aapl-dip-${label}-${run_id}"

    python3.12 -m trading_engine.research "$data_dir/manifest.json" \
      --strategy aapl-dip --vwap-bars "$data_dir/vwap-minute-bars.json" \
      --holdout-start "$holdout" --replay-workers 4 \
      --output "${prefix}.json" 2>&1 | tee "${prefix}.log"
  }

  run_batch nov17-20 2026-11-19
  run_batch nov23-24 2026-11-24
  run_batch nov25-dec02 2026-11-30
  echo "Run ID: $run_id"
)
```
