"""Rebuild Gemini's New York-close score and run a separate daily paper replay."""

import argparse
import csv
import json
import lzma
import sqlite3
import struct
import time as clock
from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, date, datetime, time, timedelta
from math import isfinite, prod
from pathlib import Path
from urllib.error import HTTPError
from urllib.request import Request, urlopen

from .claude_gemini import daily_return_factors
from .gemini_ibs import Bar, DAY, MARKETS, NY, jpy_closes, read_rows, replay
from .hybrid_forward import MONTHLY, START_CASH, deposits_due, gemini_signal
from .hybrid_forward_feed import BASELINE, ROOT

MINUTE = timedelta(minutes=1)
ROLL = time(17)
LOOKBACK = 60
MINUTE_ROW = struct.Struct(">5If")
INSTRUMENTS = {name: market.instrument.upper() for name, market in MARKETS.items()} | {"USDJPY": "USDJPY"}
SEED_FIELDS = ("market", "date", "open", "high", "low", "close")
ARCHIVE = "https://www.dukascopy.com/datafeed"
# The index session ends at 16:15 New York. Gold and USD/JPY trade later.
LAST_ACTIVITY = {"US500": time(16), "JP225": time(16), "XAUUSD": time(16, 45), "USDJPY": time(16, 45)}


def session_day(stamp):
    local = stamp.astimezone(NY)
    return local.date() + DAY if local.time() >= ROLL else local.date()


def cutoff(day):
    return datetime.combine(day, ROLL, NY).astimezone(UTC)


def days_between(first, last):
    return (first + i * DAY for i in range((last - first).days + 1))


def checked_bar(prices):
    bar = Bar(*map(float, prices))
    if not 0 < bar.low <= min(bar.open, bar.close) <= max(bar.open, bar.close) <= bar.high < float("inf"):
        raise ValueError("Invalid Dukascopy bid candle")
    return bar


def import_seed(source, output):
    """Convert the reproduced contest CSVs to explicit session-ending dates."""
    output.parent.mkdir(parents=True, exist_ok=True)
    with output.open("x", newline="") as handle:
        writer = csv.writer(handle)
        writer.writerow(SEED_FIELDS)
        for market in MARKETS:
            for row in read_rows(source / f"{market}_D1.csv"):
                opened = datetime.fromisoformat(row["time"]).replace(tzinfo=UTC)
                if opened.astimezone(NY).time() != ROLL:
                    raise ValueError(f"Unexpected New York opening timestamp for {market}")
                bar = checked_bar(row[field] for field in SEED_FIELDS[2:])
                writer.writerow((market, session_day(opened), bar.open, bar.high, bar.low, bar.close))


def load_seed(path):
    bars = {market: {} for market in MARKETS}
    for row in read_rows(path):
        day = date.fromisoformat(row["date"])
        series = bars[row["market"]]
        if day.weekday() >= 5 or day in series:
            raise ValueError("Duplicate or weekend New York seed session")
        bar = checked_bar(row[field] for field in SEED_FIELDS[2:])
        if bar.high > bar.low:
            series[day] = bar
    if not all(bars.values()):
        raise ValueError("New York history seed is missing a market")
    # Start the minute rebuild from the last common session to avoid dropping
    # sessions when a market has a different last dated row.
    through = min(max(series) for series in bars.values())
    return {market: {day: b for day, b in series.items() if day <= through}
            for market, series in bars.items()}, through


def decode_minutes(raw, day):
    midnight = datetime.combine(day, time(), UTC)
    previous = -1
    rows = []
    for seconds, open_, close, low, high, volume in MINUTE_ROW.iter_unpack(lzma.decompress(raw)):
        if not previous < seconds < 86400 or seconds % 60 or not isfinite(volume) or volume < 0:
            raise ValueError(f"Malformed minute data for {day}")
        previous = seconds
        if volume:
            rows.append((midnight + timedelta(seconds=seconds),
                         checked_bar(price / 1000 for price in (open_, high, low, close))))
    return rows


def get_minutes(cache, market, day, now):
    path = cache / f"{market}-{day}.bi5"
    if path.is_file():
        return decode_minutes(path.read_bytes(), day)
    url = (f"{ARCHIVE}/{INSTRUMENTS[market]}/{day.year}/{day.month - 1:02d}/"
           f"{day.day:02d}/BID_candles_min_1.bi5")
    with urlopen(Request(url, headers={"Accept": "application/octet-stream"}), timeout=15) as response:
        raw = response.read()
    rows = decode_minutes(raw, day)
    # A current UTC-day download may be truncated at the latest market minute.
    # Once the file has crossed midnight, keep a copy only when it contains data.
    if day < now.date() and rows:
        temporary = path.with_suffix(".part")
        temporary.write_bytes(raw)
        temporary.replace(path)
    return rows


def build_session(market, day, rows):
    start, end = cutoff(day - DAY), cutoff(day)
    included = [(stamp, bar) for stamp, bar in rows if start <= stamp < end]
    if not included or included[-1][0].astimezone(NY).time() < LAST_ACTIVITY[market]:
        raise ValueError(f"{market} archive has no verified late-session coverage for {day}")
    if market == "USDJPY":
        target = end - 5 * MINUTE
        match = next((bar for stamp, bar in reversed(included) if stamp == target), None)
        if match is None:
            raise ValueError(f"Missing USD/JPY conversion for {day}")
        return 1 / match.close
    candles = [bar for _, bar in included]
    return Bar(candles[0].open, max(bar.high for bar in candles), min(bar.low for bar in candles),
               candles[-1].close)


def extend_history(bars, rates, seed_end, through, cache, now):
    if through <= seed_end:
        return through, None
    # The public daily file can appear late or contain only part of the current UTC day.
    archive_through = min(through, now.date() - DAY)
    requested = [day for day in days_between(seed_end + DAY, archive_through) if day.weekday() < 5]
    needed = {(market, utc_day)
              for market in INSTRUMENTS for day in requested for utc_day in (day - DAY, day)
              if market != "USDJPY" or day + DAY not in rates}
    cache.mkdir(parents=True, exist_ok=True)
    with ThreadPoolExecutor(max_workers=4) as pool:
        jobs = {key: pool.submit(get_minutes, cache, *key, now) for key in sorted(needed)}
        minutes, unavailable = {}, {}
        for key, job in jobs.items():
            try:
                minutes[key] = job.result()
            except (OSError, ValueError, lzma.LZMAError, struct.error) as error:
                unavailable[key] = f"HTTP {error.code}" if isinstance(error, HTTPError) else type(error).__name__
    last = seed_end
    for day in requested:
        missing = [(market, utc_day, unavailable[market, utc_day])
                   for market, utc_day in unavailable
                   if utc_day in (day - DAY, day) and (market != "USDJPY" or day + DAY not in rates)]
        if missing:
            market, utc_day, error = missing[0]
            return last, f"{market} minute archive unavailable for {utc_day} ({error})"
        try:
            completed = {market: build_session(
                market, day, minutes[market, day - DAY] + minutes[market, day])
                for market in MARKETS}
            if day + DAY not in rates:
                rates[day + DAY] = build_session("USDJPY", day, minutes["USDJPY", day - DAY] + minutes["USDJPY", day])
        except ValueError as error:
            return last, str(error)
        for market, bar in completed.items():
            if bar.high > bar.low:
                bars[market][day] = bar
        last = day
    if archive_through < through and through.weekday() < 5:
        return max(archive_through, seed_end), f"Waiting for the completed UTC archive for {through}"
    return through, None


def ranking(bars, rates, through, baseline=BASELINE):
    rows = list(read_rows(baseline))
    first = date.fromisoformat(rows[0]["date"])
    deposits = {date.fromisoformat(row["date"]): float(row["deposit_usd"]) for row in rows}
    if through < first + (LOOKBACK - 1) * DAY:
        raise ValueError("Expected 60 completed calendar days in the New York ranking")
    if any(sum(day < first for day in series) < 21 for series in bars.values()):
        raise ValueError("Expected 21 completed sessions per market before the ranking replay start")
    daily, _, _ = replay(bars, rates, first, through, starting_equity=START_CASH,
                         single_position=True, deposits=deposits)
    factors = daily_return_factors(daily, deposits)[-LOOKBACK:]
    return dict(start=str(factors[0][0]), through=str(factors[-1][0]),
                completed_days=len(factors), return_pct=100 * (prod(r for _, r in factors) - 1),
                daily_factors=[dict(date=str(day), factor=value) for day, value in factors])


def entry_candidates(bars, day):
    candidates = []
    if day.weekday() >= 5:
        return candidates
    for market, series in bars.items():
        signal = gemini_signal(series, day)
        if signal is not None:
            strength, close, distance = signal
            if (strength > .8 if market == "XAUUSD" else strength < .2) and close > distance > 0:
                candidates.append(dict(market=market, ibs=strength, stop=close - distance))
    return candidates


def trial_dates(path):
    with sqlite3.connect(f"{path.resolve().as_uri()}?mode=ro", uri=True) as connection:
        row = connection.execute("SELECT state FROM snapshot WHERE id=1").fetchone()
    if not row:
        raise ValueError("The control paper trial has no saved start")
    state = json.loads(row[0])
    return tuple(datetime.fromisoformat(state[field]) for field in ("start", "end"))


def control_priority(path):
    with sqlite3.connect(f"{path.resolve().as_uri()}?mode=ro", uri=True) as connection:
        row = connection.execute("SELECT time, details FROM events WHERE type='priority_mark' "
                                 "ORDER BY id DESC LIMIT 1").fetchone()
    if row is not None:
        detail = json.loads(row[1])
        return dict(observed_at=row[0], claude_return_pct=100 * detail["claude"],
                    gemini_utc_return_pct=100 * detail["gemini"])
    return None


def paper_replay(bars, rates, start, end, through):
    """Replay full sessions within the prospective observation interval."""
    first = session_day(start) + DAY
    while first.weekday() >= 5:
        first += DAY
    last = min(through, session_day(end) - DAY)
    if last < first:
        return dict(first_entry_session=str(first), completed_sessions=0, entries=0,
                    ending_equity_usd=START_CASH, trades=[])
    funding = {"start": start.isoformat(), "end": end.isoformat(), "deposits": []}
    deposits = {session_day(datetime.combine(date.fromisoformat(label), time(), UTC)): MONTHLY
                for label in deposits_due(funding, cutoff(last))}
    # Replay the preceding session to form the first signal without opening a
    # position before the observation interval.
    signal_day = first - DAY
    while signal_day.weekday() >= 5:
        signal_day -= DAY
    daily, trades, _ = replay(bars, rates, signal_day, last, starting_equity=START_CASH,
                             single_position=True, reserve_day=lambda day: day < first,
                             deposits=deposits)
    return dict(first_entry_session=str(first), through=str(last),
                completed_sessions=sum(any(day in series for series in bars.values())
                                       for day in days_between(first, last)),
                entries=len(trades), ending_equity_usd=round(daily[-1][1], 2),
                trades=[dict(market=t.market, entry_session=str(t.entry_day), entry=t.entry,
                             exit_session=str(t.exit_day) if t.exit_day else None,
                             exit=t.exit, reason=t.exit_reason, net_usd=t.net_usd) for t in trades])


def save_snapshot(path, snapshot):
    temporary = path.with_suffix(".tmp")
    temporary.write_text(json.dumps(snapshot, indent=2, allow_nan=False) + "\n")
    temporary.replace(path)


def run(args):
    args.directory.mkdir(parents=True, exist_ok=True)
    started_path = args.directory / "started.json"
    started = None
    if args.follow and started_path.is_file():
        started = datetime.fromisoformat(json.loads(started_path.read_text())["started"])
    control_end = trial_dates(args.control)[1] if args.follow else None
    while True:
        now = datetime.now(UTC)
        through = session_day(min(now, control_end) if control_end else now) - DAY
        bars, seed_end = load_seed(args.seed)
        rates = jpy_closes(args.jpy_bid)
        waiting = None
        try:
            rebuilt_through, waiting = extend_history(bars, rates, seed_end, through, args.directory / "cache", now)
            if args.follow and started is None and rebuilt_through == through:
                if now >= control_end:
                    raise ValueError("The control trial has already ended")
                started = now
                save_snapshot(started_path, {"started": started.isoformat()})
            score = ranking(bars, rates, rebuilt_through)
            result = dict(as_of=now.isoformat(), requested_through=str(through), seed_through=str(seed_end),
                          score=score, waiting_for_archive=waiting,
                          next_session_candidates=entry_candidates(bars, through + DAY) if not waiting else None)
            if started:
                result["paper_replay"] = paper_replay(bars, rates, started, control_end, rebuilt_through)
                result["control_latest_priority"] = control_priority(args.control)
                result["observation_start"] = started.isoformat()
                result["observation_end"] = control_end.isoformat()
            save_snapshot(args.directory / "latest.json", result)
            if not waiting:
                save_snapshot(args.directory / f"through-{through}.json", result)
            if not args.follow:
                result["score"].pop("daily_factors")
                print(json.dumps(result, indent=2))
                return
        except (OSError, ValueError, lzma.LZMAError, struct.error) as error:
            if not args.follow:
                raise
            waiting = str(error)
            print(f"New York shadow is waiting for a verified archive: {error}", flush=True)
        if control_end and now >= control_end and (not waiting or now >= control_end + DAY):
            return
        clock.sleep(300)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--directory", type=Path, default=Path("runs/gemini-ny-shadow"))
    parser.add_argument("--seed", type=Path, default=Path("runs/gemini-ny-shadow/seed.csv"))
    parser.add_argument("--jpy-bid", type=Path, default=None)
    parser.add_argument("--control", type=Path, default=Path("runs/hybrid-forward/trial.sqlite3"))
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--import-seed", type=Path)
    mode.add_argument("--follow", action="store_true")
    args = parser.parse_args()
    if args.import_seed:
        import_seed(args.import_seed, args.seed)
    else:
        if args.jpy_bid is None:
            args.jpy_bid, = ROOT.glob("usdjpy-m5-bid-*.csv")
        run(args)


if __name__ == "__main__":
    main()
