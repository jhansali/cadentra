"""Point-in-time, one-second decision features and nanosecond execution tapes."""
from dataclasses import dataclass
import json
from pathlib import Path

import duckdb
import numpy as np

from .alpaca_history import file_digest
from .backtest import SECOND, timestamp_ns
from .scalp_data import save


@dataclass
class Tape:
    q: dict
    t: dict
    f: dict
    audit: dict


def read_stream(con, root, manifest, key):
    directory = root / key
    state_path = directory / "state.json"
    if file_digest(state_path) != manifest["streams"][key]["digest"]:
        raise ValueError(f"Changed checkpoint {key}")
    state = json.loads(state_path.read_text())
    req = state["request"]
    if not state["complete"] or key != f"{req['session']['date']}/{req['symbol']}/{req['kind']}" or req["feed"] != "sip":
        raise ValueError(f"Bad stream {key}")
    paths = []
    for part in state["parts"]:
        path = directory / part["file"]
        if file_digest(path) != part["sha256"]:
            raise ValueError(f"Changed ticks {path}")
        paths.append(str(path))
    if key.endswith("/quotes"):
        fields = "ns,bid,ask,bs,az,conditions IN ('','R',' ') AS regular"
    else:
        fields = """ns, price, size, regexp_full_match(conditions, '[@ FI]*') AS regular,
                    hash(exchange,id,ns,price,size) AS signature"""
    rows = con.execute(f"SELECT {fields} FROM read_parquet(?)", [paths]).fetchnumpy()
    ns = rows["ns"]
    if (len(ns) != state["count"] or ns[0] != state["first"] or ns[-1] != state["last"]
            or np.any(ns[1:] < ns[:-1])):
        raise ValueError(f"Incomplete or reordered {key}")
    return rows


def lag(x, n):
    y = np.empty_like(x, dtype=float)
    y[:n] = np.nan
    y[n:] = x[:-n]
    return y


def rolling(x, n):
    total = np.cumsum(np.nan_to_num(x), dtype=float)
    return total - np.nan_to_num(lag(total, n))


def ema(x, n):
    weights = (1 - 2 / (n + 1)) ** np.arange(n)
    observed = np.convolve(np.isfinite(x), weights, mode="full")[:len(x)]
    smoothed = np.convolve(np.nan_to_num(x), weights, mode="full")[:len(x)]
    return smoothed / np.where(observed >= weights.sum() / 2, observed, np.nan)


def features(q, t, seconds):
    clock = np.arange(seconds, dtype=np.int64) * SECOND
    index = q["ns"].searchsorted(clock, side="right") - 1
    i = index.clip(min=0)
    age = (clock - q["ns"][i]) / 1e6
    good = (index >= 0) & q["valid"][i] & (age <= 1000)
    bid, ask, bs, az = (q[k][i] for k in ("bid", "ask", "bs", "az"))
    mid = np.where(good, (bid + ask) / 2, np.nan)
    spread = ask - bid
    imbalance = (bs - az) / np.maximum(1, bs + az)
    f = dict(bid=bid, ask=ask, bs=bs, az=az, mid=mid, spread=spread, bps=spread / mid * 1e4,
             imbalance=imbalance, micro=mid + spread * imbalance / 2, age=age, second=clock // SECOND)
    for n in (1, 5, 15, 30, 60):
        f[f"r{n}"] = (mid / lag(mid, n) - 1) * 1e4

    def bucket(ns, values):
        return np.bincount((ns + SECOND - 1) // SECOND, weights=values, minlength=seconds)[:seconds]

    # Signed changes in displayed liquidity on every update, including price changes.
    ofi = np.zeros(seconds)
    depth = np.zeros(seconds)
    for side, qty, sign in [("bid", "bs", 1), ("ask", "az", -1)]:
        px, size = q[side], q[qty]
        change = sign * np.diff(px)
        valid = q["valid"][1:] & q["valid"][:-1]
        delta = np.where(change >= 0, size[1:], 0) - np.where(change <= 0, size[:-1], 0)
        ofi += sign * bucket(q["ns"][1:], np.where(valid, delta, 0))
        depth += bucket(q["ns"][1:], np.where(valid, abs(delta), 0))
    f["ofi"] = rolling(ofi, 5) / np.maximum(1, rolling(depth, 5))
    prior = q["ns"].searchsorted(t["ns"], side="left") - 1
    j = prior.clip(min=0)
    known = (prior >= 0) & q["valid"][j] & (t["ns"] - q["ns"][j] <= SECOND)
    aggressor = np.where(known, np.sign(t["price"] - (q["bid"][j] + q["ask"][j]) / 2), 0)
    volume = bucket(t["ns"], t["size"])
    signed = bucket(t["ns"], aggressor * t["size"])
    f["trade_flow"] = rolling(signed, 5) / np.maximum(1, rolling(volume, 5))
    f["flow"] = 0.5 * f["trade_flow"] + 0.3 * f["ofi"] + 0.2 * imbalance
    f["prev_flow"] = lag(f["flow"], 5)
    f["frequency"] = rolling(bucket(t["ns"], None), 5) / 5
    vol60 = rolling(volume, 60)
    f["rvol"] = 12 * rolling(volume, 5) / np.maximum(1, vol60)
    f["vwap"] = rolling(bucket(t["ns"], t["price"] * t["size"]), 60) / np.where(vol60 > 0, vol60, np.nan)
    dev = (mid / f["vwap"] - 1) * 1e4
    n = rolling(np.isfinite(dev), 60)
    f["z"] = dev / np.maximum(0.1, np.sqrt(rolling(dev ** 2, 60) / np.maximum(1, n)))
    f["vol"] = np.sqrt(rolling(f["r1"] ** 2, 30) / np.maximum(1, rolling(np.isfinite(f["r1"]), 30)))
    fast, slow = ema(mid, 10), ema(mid, 30)
    f["slope"] = (fast / lag(fast, 5) - 1) * 1e4
    f["cross"] = (fast / slow - 1) * 1e4
    f["trend"] = (f["cross"] + f["slope"] + 0.25 * f["r30"]) / np.maximum(f["vol"], 1)
    f["ready"] = (clock >= 60 * SECOND) & (n >= 45) & np.isfinite(f["trend"] + f["r60"] + f["z"] + f["r5"] + f["r15"] + f["r1"]) & (f["frequency"] > 0)
    return f


def load_symbol(con, root, manifest, session, symbol):
    key = session["date"] + "/" + symbol
    start, end = timestamp_ns(session["open"]), timestamp_ns(session["close"])
    q, t = (read_stream(con, root, manifest, key + "/" + kind) for kind in ("quotes", "trades"))
    audit = {}
    for kind, stream in (("quotes", q), ("trades", t)):
        ns = stream["ns"]
        if ns[0] < start or ns[-1] >= end:
            raise ValueError(f"Outside regular hours {key}")
        audit[kind] = dict(rows=len(ns), first_delay_s=float((ns[0]-start)/SECOND),
                           end_gap_s=float((end-ns[-1])/SECOND), max_gap_s=float(np.diff(ns).max(initial=0)/SECOND))
        stream["ns"] = ns - start
    q["valid"] = (q.pop("regular") & (q["bid"] > 0) & (q["ask"] >= q["bid"]) &
                  (q["bs"] > 0) & (q["az"] > 0) & np.isfinite(q["ask"]))
    signature = t.pop("signature")
    unique = np.zeros(len(signature), dtype=bool)
    unique[np.unique(signature, return_index=True)[1]] = True
    valid = unique & t.pop("regular") & (t["price"] > 0) & (t["size"] > 0) & np.isfinite(t["price"] + t["size"])
    audit.update(duplicate_trades=int((~unique).sum()), excluded_trades=int((~valid).sum()),
                 invalid_quotes=int((~q["valid"]).sum()))
    t = {k: v[valid] for k, v in t.items()}
    if not valid.any() or not q["valid"].any():
        raise ValueError(f"No usable data for {key}")
    f = features(q, t, (end - start) // SECOND)
    return Tape(q, t, f, audit)


def load_day(root: Path, manifest, session):
    result = {}
    with duckdb.connect(config={"threads": 2, "preserve_insertion_order": True}) as con:
        for symbol in ["QQQ"] + sorted(set(manifest["symbols"]) - {"QQQ"}):
            tape = load_symbol(con, root, manifest, session, symbol)
            if symbol == "QQQ":
                # Only the benchmark features are needed to trade the constituents.
                tape.q.clear()
                tape.t.clear()
            tape.f["relative"] = tape.f["r30"] - result["QQQ"].f["r30"] if symbol != "QQQ" else np.zeros_like(tape.f["mid"])
            result[symbol] = tape
    save(root / session["date"] / "validation.json", {s: t.audit for s, t in result.items()})
    return result
