"""Read-only, checkpointed historical SIP import. One immutable partition per stream."""
import argparse
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import datetime, timedelta, timezone
import gzip
import json
from pathlib import Path

import pyarrow as pa
import pyarrow.parquet as pq

from .alpaca_history import DATA, NEW_YORK, PAPER, AlpacaHistory, file_digest, utc_session_times
from .backtest import timestamp_ns
from .research import SUBSECTORS

SYMBOLS = sorted([*SUBSECTORS, "QQQ"])
ROOT = Path("data/scalp-sip")
SCHEMAS = {
    "quotes": pa.schema([("ns", pa.int64()), ("bid", pa.float64()), ("ask", pa.float64()),
                         ("bs", pa.int64()), ("az", pa.int64()), ("bx", pa.string()), ("ax", pa.string()),
                         ("conditions", pa.string()), ("tape", pa.string())]),
    "trades": pa.schema([("ns", pa.int64()), ("price", pa.float64()), ("size", pa.float64()),
                         ("exchange", pa.string()), ("id", pa.string()), ("conditions", pa.string()),
                         ("tape", pa.string()), ("trf", pa.string()), ("trf_timestamp", pa.string())]),
}


def save(path, obj):
    temp = path.with_suffix(".tmp")
    temp.write_text(json.dumps(obj, indent=2) + "\n")
    temp.replace(path)


def calendar(client, start, end):
    now = datetime.now(timezone.utc)
    last = end or now.astimezone(NEW_YORK).date().isoformat()
    first = start or (datetime.fromisoformat(last) - timedelta(days=18)).date().isoformat()
    rows = client.get(PAPER, "calendar", start=first, end=last)
    sessions = []
    for row in rows:
        opened, closed = utc_session_times(row)
        if datetime.fromisoformat(closed) + timedelta(minutes=16) <= now:
            sessions.append(dict(date=row["date"], open=opened, close=closed, settles=row["settlement_date"]))
        elif end:
            raise ValueError("Requested session is still within the delayed SIP interval")
    if not start:
        sessions = sessions[-5:]
    if not sessions or (not start and len(sessions) != 5):
        raise ValueError("Insufficient completed sessions")
    return sessions


def legacy_index(sessions):
    wanted = {s["date"]: s for s in sessions}
    index = {}
    for path in sorted(Path("data").glob("*/manifest.json")):
        manifest = json.loads(path.read_text())
        if manifest.get("feed") != "sip" or manifest.get("opening_minutes") is not None:
            continue
        for row in manifest.get("sessions", []):
            day = row["date"]
            if day not in wanted or any(row[k] != wanted[day][k] for k in ("open", "close")):
                continue
            for item in row.get("files", []):
                symbol = item["symbol"]
                if symbol == "QQQ" and manifest.get("benchmark_edge_seconds") is not None:
                    continue
                source = path.parent / item["file"]
                if source.is_file():
                    index[day, symbol] = (source, item["sha256"], row["quote_counts"][symbol])
    return index


def normalize(kind, row):
    stamp = timestamp_ns(row["t"])
    conditions = "".join(row.get("c") or [])
    if kind == "quotes":
        return (stamp, float(row["bp"]), float(row["ap"]), row["bs"], row["as"],
                row.get("bx"), row.get("ax"), conditions, row.get("z"))
    return (stamp, float(row["p"]), float(row["s"]), row.get("x"), str(row["i"]),
            conditions, row.get("z"), str(row.get("trfi", "")), row.get("trft"))


def legacy_rows(source, symbol):
    path, digest, count = source
    if file_digest(path) != digest:
        raise ValueError(f"Cache checksum mismatch: {path}")
    seen = 0
    with gzip.open(path, "rt") as stream:
        for line in stream:
            name, stamp, bid, ask, bs, az, conditions = json.loads(line)
            if name != symbol:
                raise ValueError(f"Foreign symbol in {path}")
            seen += 1
            yield timestamp_ns(stamp), float(bid), float(ask), bs, az, None, None, "".join(conditions), None
    if seen != count:
        raise ValueError(f"Incomplete source: {path}")


def write_part(directory, kind, rows, state, session, token):
    start, end = timestamp_ns(session["open"]), timestamp_ns(session["close"])
    last = state["last"]
    accepted = []
    for row in rows:
        stamp = row[0]
        if stamp == end:
            continue
        if not start <= stamp < end or stamp < last:
            raise ValueError(f"Out-of-order or out-of-session tick in {directory}")
        if last:
            state["max_gap_ns"] = max(state["max_gap_ns"], stamp - last)
        last = stamp
        accepted.append(row)
    if accepted:
        table = pa.Table.from_arrays(list(zip(*accepted)), schema=SCHEMAS[kind])
        path = directory / f"{len(state['parts']):06d}.parquet"
        temp = path.with_suffix(".tmp")
        pq.write_table(table, temp, compression="zstd")
        temp.replace(path)
        state["parts"].append(dict(file=path.name, rows=len(accepted), sha256=file_digest(path)))
        state["first"] = state["first"] or accepted[0][0]
        state["last"] = last
        state["count"] += len(accepted)
    state["token"] = token
    state["complete"] = token is None and state["count"] > 0
    save(directory / "state.json", state)


def fetch(client, root, session, symbol, kind, source=None):
    directory = root / session["date"] / symbol / kind
    directory.mkdir(parents=True, exist_ok=True)
    checkpoint = directory / "state.json"
    request = dict(session=session, symbol=symbol, kind=kind, feed="sip")
    state = dict(request=request, count=0, first=0, last=0, max_gap_ns=0, parts=[], token=None,
                 complete=False, source=str(source[0]) if source else "Alpaca v2")
    if checkpoint.exists():
        cached = json.loads(checkpoint.read_text())
        if cached["request"] != request:
            raise ValueError(f"Checkpoint mismatch: {directory}")
        for part in cached["parts"]:
            if file_digest(directory / part["file"]) != part["sha256"]:
                raise ValueError(f"Corrupted partition: {directory}")
        if cached["complete"]:
            return cached
        if cached["source"] == "Alpaca v2":
            state, source = cached, None
    if source:
        batch = []
        for row in legacy_rows(source, symbol):
            batch.append(row)
            if len(batch) == 100_000:
                write_part(directory, kind, batch, state, session, "legacy")
                batch = []
        write_part(directory, kind, batch, state, session, None)
    else:
        seen = set()
        while True:
            params = dict(symbols=symbol, start=session["open"], end=session["close"],
                          limit=10000, feed="sip", sort="asc", asof="-")
            if state["token"]:
                params["page_token"] = state["token"]
                seen.add(state["token"])
            page = client.get(DATA, f"stocks/{kind}", **params)
            token = page["next_page_token"]
            if token and token in seen:
                raise ValueError(f"Repeated page in {directory}")
            data = page[kind] or {}
            if set(data) - {symbol}:
                raise ValueError(f"Foreign symbol in {directory}")
            write_part(directory, kind, (normalize(kind, r) for r in data.get(symbol, [])), state, session, token)
            if not token:
                break
    if not state["complete"]:
        raise ValueError(f"Missing {directory}")
    return state


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--start")
    parser.add_argument("--end")
    parser.add_argument("--root", type=Path, default=ROOT)
    parser.add_argument("--rpm", type=int, default=150)
    parser.add_argument("--workers", type=int, choices=range(1, 9), default=5)
    args = parser.parse_args()
    client = AlpacaHistory(Path(".env"), requests_per_minute=args.rpm)
    sessions = calendar(client, args.start, args.end)
    index = legacy_index(sessions)
    args.root.mkdir(parents=True, exist_ok=True)
    manifest = dict(feed="sip", sessions=sessions, symbols=SYMBOLS, complete=False, missing=[], streams={})
    path = args.root / "scalp-manifest.json"
    save(path, manifest)
    print("Sessions", [s["date"] for s in sessions], "cached quote sources", len(index), flush=True)
    with ThreadPoolExecutor(args.workers) as net, ThreadPoolExecutor(2) as local:
        tasks = {}
        for s in sessions:
            for kind in ("trades", "quotes"):
                for symbol in SYMBOLS:
                    source = index.get((s["date"], symbol)) if kind == "quotes" else None
                    pool = local if source else net
                    job = pool.submit(fetch, client, args.root, s, symbol, kind, source)
                    tasks[job] = f"{s['date']}/{symbol}/{kind}"
        for job in as_completed(tasks):
            key = tasks[job]
            try:
                state = job.result()
                manifest["streams"][key] = {k: v for k, v in state.items() if k not in ("parts", "request", "token")}
                manifest["streams"][key]["digest"] = file_digest(args.root / key / "state.json")
                print(key, state["count"], flush=True)
            except (OSError, ValueError, KeyError) as error:
                manifest["missing"].append(key)
                print("FAILED", key, error, flush=True)
            save(path, manifest)
    manifest["complete"] = not manifest["missing"]
    save(path, manifest)
    if not manifest["complete"]:
        raise SystemExit("Incomplete download. Rerun to resume.")


if __name__ == "__main__":
    main()
