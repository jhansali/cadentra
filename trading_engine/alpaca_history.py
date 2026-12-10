"""Read-only Alpaca paper authentication and historical quote acquisition."""

import argparse
from collections import Counter
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import date, datetime, timedelta, timezone
from decimal import Decimal
import gzip
import hashlib
from http.client import IncompleteRead
import json
import os
from pathlib import Path
import re
import sys
from threading import Lock, local
import time
from urllib.error import HTTPError, URLError
from urllib.parse import urlencode
from urllib.request import HTTPRedirectHandler, Request, build_opener
from zoneinfo import ZoneInfo


PAPER = "https://paper-api.alpaca.markets/v2"
DATA = "https://data.alpaca.markets/v2"
NEW_YORK = ZoneInfo("America/New_York")
KEY_NAMES = ("APCA_API_KEY_ID", "APCA_API_SECRET_KEY")


class NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


def credentials(path: Path) -> dict[str, str]:
    values = {}
    if path.is_file():
        for line in path.read_text().splitlines():
            name, _, value = line.strip().removeprefix("export ").partition("=")
            if name.strip() in KEY_NAMES:
                values[name.strip()] = value.strip().strip("\"'")
    for name in KEY_NAMES:
        if name not in values:
            values[name] = os.environ.get(name, "")
        if not values[name] or not values[name].isascii() or not values[name].isalnum():
            raise ValueError(f"Missing or invalid {name}")
    return {"APCA-API-KEY-ID": values[KEY_NAMES[0]], "APCA-API-SECRET-KEY": values[KEY_NAMES[1]]}


class AlpacaHistory:
    def __init__(self, env: Path, *, requests_per_minute: int = 180):
        if not 1 <= requests_per_minute <= 200:
            raise ValueError("Expected 1–200 requests per minute")
        self.requests_per_minute = requests_per_minute
        self.headers = credentials(env)
        self.openers = local()
        self.quota_lock = Lock()
        self.next_request = 0.0

    def get(self, endpoint: str, path: str, **params):
        query = urlencode(params)
        request = Request(f"{endpoint}/{path}?{query}", headers={**self.headers, "Accept-Encoding": "gzip"})
        opener = getattr(self.openers, "opener", None)
        if opener is None:
            self.openers.opener = opener = build_opener(NoRedirect())
        for attempt in range(4):
            try:
                if endpoint == DATA:
                    with self.quota_lock:
                        time.sleep(max(0, self.next_request - time.monotonic()))
                        self.next_request = time.monotonic() + 60 / self.requests_per_minute
                with opener.open(request, timeout=25) as response:
                    content = response.read()
                    if response.headers.get("Content-Encoding") == "gzip":
                        content = gzip.decompress(content)
                    return json.loads(content, parse_float=Decimal)
            except HTTPError as error:
                if attempt == 3 or error.code not in {429, 500, 502, 503, 504}:
                    raise ValueError(f"Alpaca {path}: HTTP {error.code}") from None
                if error.code == 429:
                    reset = error.headers.get("X-RateLimit-Reset", "")
                    wait = int(reset) - time.time() + 1 if reset.isdecimal() else 60
                    time.sleep(max(1, min(wait, 65)))
                else:
                    time.sleep(2 ** attempt)
            except (URLError, TimeoutError, ConnectionError, IncompleteRead,
                    EOFError, gzip.BadGzipFile, json.JSONDecodeError) as error:
                if attempt == 3:
                    reason = error.reason if isinstance(error, URLError) else type(error).__name__
                    raise ValueError(f"Alpaca {path}: incomplete request ({reason})") from None
                time.sleep(2 ** attempt)
        raise AssertionError("retry loop exhausted")

    def verify(self) -> None:
        account = self.get(PAPER, "account")
        if account.get("status") != "ACTIVE" or account.get("account_blocked"):
            raise ValueError("Alpaca paper credentials authenticated but the account is unavailable")
        print("Alpaca paper account: HTTP 200, active", flush=True)
        if account.get("trading_blocked") or account.get("trade_suspended_by_user"):
            print("Alpaca account currently blocks order placement", flush=True)

    def quote_pages(self, symbols: list[str], start: str, end: str, feed: str):
        return self.history_pages("quotes", symbols, start, end, feed)

    def minute_bar_pages(self, symbols: list[str], start: str, end: str, feed: str):
        return self.history_pages("bars", symbols, start, end, feed, timeframe="1Min", adjustment="raw")

    def history_pages(self, kind: str, symbols: list[str], start: str, end: str, feed: str, **extra):
        request = dict(symbols=",".join(symbols), start=start, end=end, limit=10_000,
                       feed=feed, sort="asc", asof="-", **extra)
        used_tokens = set()
        while True:
            page = self.get(DATA, f"stocks/{kind}", **request)
            yield page[kind] or {}
            token = page.get("next_page_token")
            if not token:
                return
            if token in used_tokens:
                raise ValueError(f"Alpaca repeated a page token for {kind}")
            used_tokens.add(token)
            request["page_token"] = token


def utc_session_times(row: dict) -> tuple[str, str]:
    return tuple(datetime.fromisoformat(f"{row['date']}T{row[field]}")
                 .replace(tzinfo=NEW_YORK).astimezone(timezone.utc).isoformat()
                 for field in ("open", "close"))


def download_symbol(client: AlpacaHistory, output: Path, day: str, symbol: str,
                    opened: str, closed: str, feed: str, benchmark_seconds: int | None) -> dict:
    filename = f"{day}-{symbol}.jsonl.gz"
    path = output / filename
    metadata = output / f"{filename}.metadata.json"
    settings = dict(symbol=symbol, open=opened, close=closed, feed=feed, benchmark_seconds=benchmark_seconds)
    if metadata.is_file() and path.is_file():
        checkpoint = json.loads(metadata.read_text())
        if checkpoint["request"] == settings and checkpoint["sha256"] == file_digest(path):
            return checkpoint
        raise ValueError(f"Cached snapshot does not match the request for {day} {symbol}")
    ranges = [(opened, closed)]
    if benchmark_seconds:
        span = timedelta(seconds=benchmark_seconds)
        head = (datetime.fromisoformat(opened) + span).isoformat()
        tail = (datetime.fromisoformat(closed) - span).isoformat()
        ranges = [(opened, head), (tail, closed)]
    temp = output / f".{filename}.partial"
    count = 0
    flags = Counter()
    with gzip.open(temp, "wt", encoding="utf-8", compresslevel=3) as file:
        for start, end in ranges:
            before = count
            for page in client.quote_pages([symbol], start, end, feed):
                for quote in page.get(symbol, []):
                    count += 1
                    flags.update(quote.get("c", []))
                    file.write(json.dumps([symbol, quote["t"], str(quote["bp"]), str(quote["ap"]),
                                          quote["bs"], quote["as"], quote.get("c", [])],
                                          separators=(",", ":")) + "\n")
            if count == before:
                raise ValueError(f"Missing quotes for {day} {symbol} from {start} to {end}")
    temp.replace(path)
    checkpoint = dict(request=settings, file=filename, sha256=file_digest(path), count=count, conditions=dict(flags))
    temp_metadata = metadata.with_suffix(".partial")
    temp_metadata.write_text(json.dumps(checkpoint))
    temp_metadata.replace(metadata)
    return checkpoint


def file_digest(path: Path) -> str:
    with path.open("rb") as file:
        return hashlib.file_digest(file, "sha256").hexdigest()


def reuse_sessions(path: Path, output: Path, symbols: list[str], feed: str) -> tuple[dict, int]:
    source = json.loads(path.read_text())
    benchmark_seconds = source.get("benchmark_edge_seconds")
    if (source.get("feed") != feed or source.get("opening_minutes") is not None
            or source.get("size_unit") != "shares" or not isinstance(benchmark_seconds, int) or benchmark_seconds <= 0):
        raise ValueError("An extension requires a same-feed full-session manifest with sharded quote files and QQQ edges")
    sessions = {}
    for row in source["sessions"]:
        day = row["date"]
        universe = set(row["universe"])
        files = row.get("files", [])
        expected = universe | {"QQQ"}
        if (day in sessions or len(files) != len(expected) or {item["symbol"] for item in files} != expected
                or row["quote_counts"].keys() != expected):
            raise ValueError(f"Missing or duplicate source quote files for {day}")
        if universe.intersection(symbols):
            raise ValueError(f"--symbols must contain only new stock symbols for {day}")
        reused = []
        for item in files:
            filename = path.parent / item["file"]
            if file_digest(filename) != item["sha256"]:
                raise ValueError(f"Source quote checksum mismatch for {day} {item['symbol']}")
            reused.append(dict(item, file=os.path.relpath(filename, output)))
        sessions[day] = dict(row, files=reused, universe=sorted(universe.union(symbols)),
                             quote_counts=dict(row["quote_counts"]), quote_conditions=Counter(row["quote_conditions"]))
    return sessions, benchmark_seconds


def calendar_sessions(client: AlpacaHistory, start: date | None, end: date | None, symbols: list[str]) -> dict:
    now = datetime.now(timezone.utc)
    if start is None or end is None or start < date(2025, 11, 3) or end < start or end > now.astimezone(NEW_YORK).date():
        raise ValueError("Use historical sessions from November 3, 2025 onward")
    sessions = {}
    for row in client.get(PAPER, "calendar", start=start, end=end):
        day, settles = row["date"], row.get("settlement_date")
        opened, closed = utc_session_times(row)
        if not settles or settles <= day or datetime.fromisoformat(closed) + timedelta(minutes=15) > now:
            raise ValueError(f"Missing settlement date or session data still recent for {day}")
        sessions[day] = dict(date=day, open=opened, close=closed, settles=settles, universe=symbols,
                             files=[], quote_counts={}, quote_conditions=Counter())
    return sessions


def download_parallel(client: AlpacaHistory, output: Path, start: date | None, end: date | None,
                      symbols: list[str], feed: str, workers: int, *, extend_manifest: Path | None = None,
                      full_qqq: bool = False) -> None:
    manifest_path = output / "manifest.json"
    if manifest_path.exists():
        raise ValueError("Destination already contains a completed quote manifest")
    if extend_manifest is None:
        sessions = calendar_sessions(client, start, end, symbols)
        benchmark_seconds = None if full_qqq else 30
        fetch_symbols = sorted([*symbols, "QQQ"])
    else:
        sessions, benchmark_seconds = reuse_sessions(extend_manifest, output, symbols, feed)
        fetch_symbols = symbols
    if not sessions:
        raise ValueError("No market sessions found")
    output.mkdir(parents=True, exist_ok=True)
    with ThreadPoolExecutor(max_workers=workers) as executor:
        jobs = {executor.submit(download_symbol, client, output, day, symbol, row["open"], row["close"],
                                feed, benchmark_seconds if symbol == "QQQ" else None): (day, symbol)
                for day, row in sessions.items() for symbol in fetch_symbols}
        try:
            for future in as_completed(jobs):
                day, symbol = jobs[future]
                result = future.result()
                row = sessions[day]
                row["files"].append(dict(file=result["file"], sha256=result["sha256"], symbol=symbol))
                row["quote_counts"][symbol] = result["count"]
                row["quote_conditions"].update(result["conditions"])
                if len(row["files"]) == len(row["universe"]) + 1:
                    row["files"].sort(key=lambda item: item["symbol"])
                    print(f"{day}: {sum(row['quote_counts'].values()):,} quotes, session complete", flush=True)
        except BaseException:
            for future in jobs:
                future.cancel()
            raise
    manifest = dict(feed=feed, source="Alpaca historical quotes v2", size_unit="shares",
                    availability="source timestamp plus modeled feed delay", opening_minutes=None,
                    benchmark_edge_seconds=benchmark_seconds, sessions=[sessions[d] for d in sorted(sessions)])
    if extend_manifest is not None:
        manifest["source_manifest_sha256"] = file_digest(extend_manifest)
    temp_manifest = output / ".manifest.partial"
    temp_manifest.write_text(json.dumps(manifest, indent=2) + "\n")
    temp_manifest.replace(manifest_path)


def download(client: AlpacaHistory, output: Path, start: date, end: date,
             symbols: list[str], feed: str, opening_minutes: int | None) -> None:
    if start < date(2025, 11, 3) or end < start or end >= datetime.now(NEW_YORK).date():
        raise ValueError("Use full historical sessions from November 3, 2025 onward")
    canary = next(client.quote_pages(["QQQ"], f"{start}T00:00:00Z", f"{end}T23:59:59Z", feed))
    if not canary.get("QQQ"):
        raise ValueError("No QQQ quotes returned for the requested window and feed")
    print(f"Alpaca historical {feed.upper()} quotes: HTTP 200, non-empty", flush=True)
    calendar = client.get(PAPER, "calendar", start=start, end=end)
    sessions = []
    output.mkdir(parents=True, exist_ok=True)
    manifest_path = output / "manifest.json"
    if manifest_path.exists():
        raise ValueError("Destination already contains a completed quote manifest")
    for row in calendar:
        if row["date"] > end.isoformat():
            break
        opened, closed = utc_session_times(row)
        day = row["date"]
        settles = row.get("settlement_date")
        if not settles or settles <= day:
            raise ValueError(f"Missing settlement date for {day}")
        if opening_minutes is not None:
            research_close = datetime.fromisoformat(opened) + timedelta(minutes=opening_minutes)
            closed = min(datetime.fromisoformat(closed), research_close).isoformat()
        filename = f"{day}.jsonl.gz"
        temp = output / f".{filename}.partial"
        counts = Counter()
        flags = Counter()
        with gzip.open(temp, "wt", encoding="utf-8") as file:
            for quotes in client.quote_pages(sorted({*symbols, "QQQ"}), opened, closed, feed):
                for symbol, rows in quotes.items():
                    for quote in rows:
                        counts[symbol] += 1
                        flags.update(quote.get("c", []))
                        file.write(json.dumps([symbol, quote["t"], str(quote["bp"]), str(quote["ap"]),
                                              quote["bs"], quote["as"], quote.get("c", [])],
                                              separators=(",", ":")) + "\n")
        if set(counts) != {*symbols, "QQQ"}:
            raise ValueError(f"Incomplete quote coverage on {day}: missing {sorted(({*symbols, 'QQQ'}) - set(counts))}")
        with temp.open("rb") as file:
            sha256 = hashlib.file_digest(file, "sha256").hexdigest()
        temp.replace(output / filename)
        sessions.append(dict(date=day, open=opened, close=closed, settles=settles, file=filename,
                             sha256=sha256, quote_counts=dict(counts), quote_conditions=dict(flags),
                             universe=symbols))
        print(f"{day}: {sum(counts.values()):,} quotes, {len(counts)} symbols", flush=True)
    if not sessions:
        raise ValueError("No market sessions found")
    manifest = dict(feed=feed, source="Alpaca historical quotes v2", size_unit="shares",
                    availability="source timestamp plus modeled feed delay", opening_minutes=opening_minutes,
                    sessions=sessions)
    with manifest_path.open("x") as file:
        json.dump(manifest, file, indent=2)
        file.write("\n")


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--env", type=Path, default=Path(".env"))
    parser.add_argument("--output", type=Path)
    parser.add_argument("--start", type=date.fromisoformat)
    parser.add_argument("--end", type=date.fromisoformat)
    parser.add_argument("--symbols", nargs="+", default=[])
    parser.add_argument("--feed", choices=("iex", "sip"), default="iex")
    parser.add_argument("--opening-minutes", type=int, help="Limit each research window to this many minutes from the exchange open")
    parser.add_argument("--workers", type=int, help="Download full sessions as independent symbol streams with this many workers")
    parser.add_argument("--full-qqq", action="store_true",
                        help="Download all regular-session QQQ quotes with --workers, instead of just the session edges")
    parser.add_argument("--extend-manifest", type=Path,
                        help="Reuse existing full-session quotes and download --symbols on the same sessions")
    args = parser.parse_args()
    if args.extend_manifest is not None and (not args.output or args.workers is None or args.start or args.end):
        parser.error("--extend-manifest requires --output and --workers and uses the saved manifest dates")
    if args.full_qqq and (not args.output or args.workers is None or args.extend_manifest is not None):
        parser.error("--full-qqq requires --output and --workers for a new dataset")
    if args.output:
        if not args.symbols or any(not re.fullmatch(r"[A-Z][A-Z0-9.]{0,9}", s) or s == "QQQ" for s in args.symbols):
            parser.error("A download requires valid stock --symbols. QQQ is added automatically.")
        if args.extend_manifest is None and (not args.start or not args.end):
            parser.error("A download requires --start and --end or --extend-manifest")
    if args.opening_minutes is not None and not 25 <= args.opening_minutes <= 390:
        parser.error("--opening-minutes must be between 25 and 390")
    if args.workers is not None and (not 1 <= args.workers <= 12 or args.opening_minutes is not None):
        parser.error("--workers requires full sessions and must be between 1 and 12")
    try:
        client = AlpacaHistory(args.env)
        client.verify()
        if args.output and args.workers:
            download_parallel(client, args.output, args.start, args.end, sorted(set(args.symbols)), args.feed,
                              args.workers, extend_manifest=args.extend_manifest, full_qqq=args.full_qqq)
        elif args.output:
            download(client, args.output, args.start, args.end, sorted(set(args.symbols)), args.feed,
                     args.opening_minutes)
    except (OSError, KeyError, ValueError) as error:
        sys.exit(str(error))


if __name__ == "__main__":
    main()
