# Historical SIP data

The December 1, 2, 3, 4, and 7, 2026 dataset covers regular US equity sessions for the fixed 30-stock research universe and QQQ. The verified manifest records **310 complete streams**, **97,294,452 quotes**, and **54,040,370 trades**. December 1–4 quotes were reused from verified SIP snapshots. Their exchange and tape fields are null because the earlier snapshots did not retain those fields. December 7 quotes and all five days of trades were downloaded with available exchange metadata.

Use Python 3.12 and install the pinned requirements in a project virtual environment.

```sh
python3.12 -m venv .venv
.venv/bin/python -m pip install -r requirements-scalping.txt
.venv/bin/python -m trading_engine.scalp_data \
  --start 2026-12-01 --end 2026-12-07 --root data/scalp-sip --rpm 150
```

The downloader uses local paper credentials and Alpaca's calendar and historical market data endpoints. With no dates it selects the five latest exchange sessions whose closes are at least 16 minutes old. An explicit range permits additional research intervals. The default budget is 150 requests per minute across workers and pages contain up to 10,000 records. Run one downloader per output root. Restart the command with the same inputs to check and reuse committed partitions. A resumed provider download continues from the committed page token. An interrupted legacy conversion restarts that symbol's local import. [Alpaca data plans](https://docs.alpaca.markets/us/docs/about-market-data-api) · [Historical trades](https://docs.alpaca.markets/us/reference/stocktrades-1) · [Historical quotes](https://docs.alpaca.markets/us/reference/stockquotes-1)

The manifest references checkpoint SHA-256 hashes, and checkpoints reference individual Zstandard Parquet partitions. The replay validates file hashes, per-stream row counts, first and last timestamps, nondecreasing order and regular-session bounds. Nanoseconds are preserved as signed integer offsets from the Unix epoch in storage. Per-day validation files record observed gaps and filtered trade and quote counts. Completed pagination is evidence of provider coverage. SIP alone cannot identify every historical exchange outage, trading halt, correction arrival or closed-book queue. Matching trade signatures are deduplicated for replay, and stale or invalid books block decisions.
