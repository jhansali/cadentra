"""Save Alpaca SIP minute bars for the stock sessions in a quote manifest."""

import argparse
from datetime import datetime, timedelta
from decimal import Decimal, InvalidOperation
import hashlib
import json
from pathlib import Path
from tempfile import NamedTemporaryFile

from .alpaca_history import AlpacaHistory
from .backtest import timestamp_ns
from .rebound import MINUTE
from .vwap import MinuteBar


def collect_bars(client: AlpacaHistory, manifest: dict) -> dict:
    result = {}
    for session in manifest["sessions"]:
        symbols = sorted(session["universe"])
        bars = {symbol: [] for symbol in symbols}
        last_start = (datetime.fromisoformat(session["close"]) - timedelta(minutes=1)).isoformat()
        for page in client.minute_bar_pages(symbols, session["open"], last_start, "sip"):
            for symbol, rows in page.items():
                bars[symbol].extend([row["t"], str(row["vw"]), row["v"]] for row in rows)
        result[session["date"]] = bars
    return result


def validate_bars(payload: dict, manifest: dict, digest: str, *,
                  only_symbol: str | None = None) -> dict[str, dict[str, list[MinuteBar]]]:
    if (payload.get("source_manifest_sha256") != digest or payload.get("feed") != "sip"
            or payload.get("timeframe") != "1Min" or payload.get("adjustment") != "raw"):
        raise ValueError("VWAP bars do not match the source manifest or requested SIP minute-bar settings")
    data = payload["bars"]
    if data.keys() != {row["date"] for row in manifest["sessions"]}:
        raise ValueError("VWAP bar sessions do not match the source manifest")
    result = {}
    for session in manifest["sessions"]:
        day = session["date"]
        opened = timestamp_ns(session["open"])
        closed = timestamp_ns(session["close"])
        if data[day].keys() != set(session["universe"]):
            raise ValueError(f"VWAP bar symbols do not match the quote universe on {day}")
        stocks = {}
        for symbol, rows in data[day].items():
            if only_symbol is not None and symbol != only_symbol:
                continue
            bars = []
            prior = opened - MINUTE
            for stamp, price, volume in rows:
                start = timestamp_ns(stamp)
                vwap = Decimal(price)
                if (not prior < start <= closed - MINUTE or start < opened or (start - opened) % MINUTE
                        or not vwap.is_finite() or vwap <= 0 or type(volume) is not int or volume <= 0):
                    raise ValueError(f"Invalid VWAP minute bar for {day} {symbol} at {stamp}")
                prior = start
                bars.append(MinuteBar(start, vwap, volume))
            stocks[symbol] = bars
        result[day] = stocks
    return result


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("manifest", type=Path)
    parser.add_argument("--output", required=True, type=Path)
    parser.add_argument("--env", type=Path, default=Path(".env"))
    args = parser.parse_args()
    try:
        source = args.manifest.read_bytes()
        manifest = json.loads(source)
        if manifest.get("feed") != "sip" or manifest.get("opening_minutes") is not None:
            raise ValueError("VWAP requires a full-session SIP quote manifest")
        digest = hashlib.sha256(source).hexdigest()
        if args.output.exists():
            payload = json.loads(args.output.read_bytes())
            bars = validate_bars(payload, manifest, digest)
        else:
            payload = dict(source_manifest_sha256=digest, feed="sip", timeframe="1Min", adjustment="raw",
                           bars=collect_bars(AlpacaHistory(args.env), manifest))
            bars = validate_bars(payload, manifest, digest)
            args.output.parent.mkdir(parents=True, exist_ok=True)
            with NamedTemporaryFile("w", dir=args.output.parent, delete=False) as file:
                temporary = Path(file.name)
                try:
                    json.dump(payload, file, separators=(",", ":"))
                    file.write("\n")
                    file.close()
                    args.output.hardlink_to(temporary)
                finally:
                    temporary.unlink()
        print(f"VWAP SIP: {sum(len(rows) for stocks in bars.values() for rows in stocks.values())} minute bars "
              f"across {len(bars)} sessions", flush=True)
    except (OSError, KeyError, ValueError, InvalidOperation) as error:
        parser.exit(1, f"{error}\n")


if __name__ == "__main__":
    main()
