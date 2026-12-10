"""Fetch supplemental QQQ SIP quotes around the strategy decision times."""

import argparse
from datetime import datetime, timedelta
import json
from pathlib import Path

from .alpaca_history import AlpacaHistory, file_digest
from .backtest import DEFAULT_REBOUND_SCAN_MINUTES, timestamp_ns
from .late_day import ENTRY_SECONDS_BEFORE_CLOSE, OPENING_SECONDS
from .rebound import REBOUND_LOOKBACK_SECONDS, SCAN_INTERVALS_MINUTES, STOCK_REFERENCE_MINUTES, rebound_checkpoints


BENCHMARK_LOOKBACK_SECONDS = 10


def benchmark_windows(manifest: dict, *, rebound: bool = False,
                      scan_minutes: int | None = None) -> dict[str, dict[str, tuple[str, str]]]:
    if (manifest.get("feed") != "sip" or manifest.get("opening_minutes") is not None
            or manifest.get("size_unit") != "shares"):
        raise ValueError("The strategy requires a full-session SIP manifest with quote sizes in shares")
    windows = {}
    for row in manifest["sessions"]:
        day = row["date"]
        if day in windows or "files" not in row:
            raise ValueError(f"Expected unique sessions with sharded stock quotes, found {day}")
        opened = datetime.fromisoformat(row["open"])
        closed = datetime.fromisoformat(row["close"])
        opening_cutoff = opened + timedelta(seconds=OPENING_SECONDS)
        entry_cutoff = closed - timedelta(seconds=ENTRY_SECONDS_BEFORE_CLOSE)
        if scan_minutes is not None:
            opened_ns = timestamp_ns(row["open"])
            checkpoints = rebound_checkpoints(opened_ns, timestamp_ns(row["close"]), scan_minutes=scan_minutes)
            if not checkpoints:
                raise ValueError(f"Session on {day} is too short for an intraday rebound check")
            timing = []
            for index, checkpoint in enumerate(checkpoints, 1):
                entry = opened + timedelta(microseconds=(checkpoint - opened_ns) // 1000)
                reference = entry - timedelta(seconds=REBOUND_LOOKBACK_SECONDS)
                timing.extend(((f"reference_{index:02d}", reference), (f"entry_{index:02d}", entry)))
        elif rebound:
            reference_cutoff = entry_cutoff - timedelta(seconds=REBOUND_LOOKBACK_SECONDS)
            if reference_cutoff - timedelta(minutes=STOCK_REFERENCE_MINUTES) < opened:
                raise ValueError(f"Session on {day} is too short for the rebound reference window")
            timing = (("reference", reference_cutoff), ("entry", entry_cutoff))
        else:
            if opening_cutoff >= entry_cutoff:
                raise ValueError(f"Session on {day} is too short for S1")
            timing = (("opening", opening_cutoff), ("entry", entry_cutoff))
        lookback = timedelta(seconds=BENCHMARK_LOOKBACK_SECONDS)
        windows[day] = {label: ((cutoff - lookback).isoformat(), cutoff.isoformat())
                        for label, cutoff in timing}
    if not windows:
        raise ValueError("Expected at least one source session")
    return windows


def collect_benchmark(client: AlpacaHistory, windows: dict) -> dict:
    data = {}
    for day, timing in windows.items():
        data[day] = {}
        for label, (start, end) in timing.items():
            rows = []
            for page in client.quote_pages(["QQQ"], start, end, "sip"):
                for quote in page.get("QQQ", []):
                    rows.append(["QQQ", quote["t"], str(quote["bp"]), str(quote["ap"]),
                                 quote["bs"], quote["as"], quote.get("c", [])])
            data[day][label] = rows
    return data


def validate_benchmark(payload: dict, windows: dict, manifest_digest: str) -> dict:
    if payload.get("feed") != "sip" or payload.get("source_manifest_sha256") != manifest_digest:
        raise ValueError("Supplemental QQQ quotes do not match the source SIP manifest")
    data = payload["quotes"]
    if data.keys() != windows.keys():
        raise ValueError("Supplemental QQQ quotes do not cover the manifest sessions")
    rows_by_day = {}
    for day, timing in windows.items():
        if data[day].keys() != timing.keys():
            raise ValueError(f"Missing or unexpected QQQ windows on {day}")
        rows_by_day[day] = []
        for label, (start, end) in timing.items():
            rows = data[day][label]
            if not rows:
                raise ValueError(f"Missing QQQ SIP quotes for {day} {label}")
            previous = timestamp_ns(start)
            cutoff = timestamp_ns(end)
            for row in rows:
                symbol, stamp, *_ = row
                observed = timestamp_ns(stamp)
                if symbol != "QQQ" or not previous <= observed <= cutoff:
                    raise ValueError(f"Unexpected symbol or quote timestamp for {day} {label}")
                previous = observed
            rows_by_day[day].extend(rows)
    return rows_by_day


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("manifest", type=Path)
    parser.add_argument("--env", type=Path, default=Path(".env"))
    parser.add_argument("--output", type=Path, required=True)
    parser.add_argument("--rebound", action="store_true", help="Fetch the one-minute reference and entry windows for rebound research")
    parser.add_argument("--rebound-scan", action="store_true", help="Fetch QQQ windows for all intraday rebound checks")
    parser.add_argument("--rebound-scan-minutes", type=int, choices=SCAN_INTERVALS_MINUTES,
                        help="Rebound check spacing when using --rebound-scan (default 30)")
    args = parser.parse_args()
    if args.rebound_scan_minutes is not None and not args.rebound_scan:
        parser.error("--rebound-scan-minutes requires --rebound-scan")
    try:
        manifest = json.loads(args.manifest.read_text())
        digest = file_digest(args.manifest)
        scan_minutes = (args.rebound_scan_minutes or DEFAULT_REBOUND_SCAN_MINUTES) if args.rebound_scan else None
        windows = benchmark_windows(manifest, rebound=args.rebound, scan_minutes=scan_minutes)
        cached = args.output.exists()
        if cached:
            payload = json.loads(args.output.read_text())
        else:
            client = AlpacaHistory(args.env)
            payload = dict(feed="sip", source_manifest_sha256=digest, quotes=collect_benchmark(client, windows))
        rows = validate_benchmark(payload, windows, digest)
        if not cached:
            args.output.parent.mkdir(parents=True, exist_ok=True)
            with args.output.open("x") as output:
                json.dump(payload, output, separators=(",", ":"))
                output.write("\n")
        print(f"QQQ SIP: {sum(map(len, rows.values()))} quotes across {len(rows)} sessions", flush=True)
    except (OSError, KeyError, ValueError) as error:
        parser.exit(1, f"{error}\n")


if __name__ == "__main__":
    main()
