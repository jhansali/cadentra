"""Prepare the shorts-only forex paper trial and verify an OANDA practice account."""

import argparse
from collections import deque
from datetime import datetime, timezone
import json
import os
from pathlib import Path
import re
import sys
from urllib.error import HTTPError, URLError
from urllib.request import HTTPRedirectHandler, Request, build_opener

import duckdb

from .forex_clock import COMMISSION, DATA_ROOT, RULES, load, opportunities, paper_return_bps

PRACTICE_HOST = "https://api-fxpractice.oanda.com"
ACCOUNT_KEYS = ("OANDA_PRACTICE_ACCOUNT_ID", "OANDA_PRACTICE_TOKEN")
INSTRUMENTS = {"USD_JPY", "EUR_USD"}


class NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


def practice_credentials(path):
    values = {key: os.environ.get(key, "") for key in ACCOUNT_KEYS}
    if path.is_file():
        for line in path.read_text().splitlines():
            key, delimiter, value = line.strip().partition("=")
            if delimiter and key in values and not values[key]:
                values[key] = value.strip().strip("'\"")
    account, token = (values[key] for key in ACCOUNT_KEYS)
    if not re.fullmatch(r"\d+(?:-\d+){3}", account) or not re.fullmatch(r"[a-zA-Z0-9_-]+", token):
        raise ValueError("Set a valid OANDA_PRACTICE_ACCOUNT_ID and OANDA_PRACTICE_TOKEN locally")
    return account, token


def check_account(path):
    account, token = practice_credentials(path)
    opener = build_opener(NoRedirect())

    def get(resource):
        request = Request(f"{PRACTICE_HOST}/v3/accounts/{account}/{resource}",
                          headers={"Authorization": f"Bearer {token}"}, method="GET")
        try:
            with opener.open(request, timeout=15) as result:
                return json.load(result)
        except HTTPError as error:
            raise ValueError(f"OANDA practice {resource} failed with HTTP {error.code}") from None
        except URLError:
            raise ValueError(f"OANDA practice {resource} could not connect") from None

    summary = get("summary")["account"]
    if summary["currency"] != "USD":
        raise ValueError("Use a USD practice account for comparison with the backtest")
    if summary["openTradeCount"] or summary["pendingOrderCount"]:
        raise ValueError("Use a dedicated practice account with no open trades or orders")
    instruments = {row["name"]: row for row in get("instruments")["instruments"]
                   if row["name"] in INSTRUMENTS}
    if instruments.keys() != INSTRUMENTS:
        raise ValueError("The practice account must support both EUR_USD and USD_JPY")
    return {
        "environment": "OANDA practice",
        "currency": summary["currency"],
        "net_asset_value": summary["NAV"],
        "instruments": {name: {field: row[field] for field in (
            "marginRate", "tradeUnitsPrecision", "minimumTradeSize", "maximumOrderUnits",
        )} for name, row in sorted(instruments.items())},
    }


def seed(history):
    sides, audit = {}, {}
    with duckdb.connect(config={"threads": 2}) as con:
        for pair in ("USDJPY", "EURUSD"):
            sides[pair], audit[pair] = load(con, history, pair)
    signals, _ = opportunities(sides)
    through = min(datetime.fromisoformat(values["last_utc"]) for values in audit.values())
    cutoff = int(through.timestamp()) * 1000
    rules = {}
    for rule in RULES:
        book = deque(({
            "date": signal["day"], "closed_bar_utc_ms": signal["exit_bar_ms"],
            "net_bps": paper_return_bps(signal, rule.pair),
        } for signal in signals if signal["tag"] == rule.tag and signal["exit_bar_ms"] <= cutoff),
            maxlen=rule.window)
        score = sum(row["net_bps"] for row in book)
        rules[rule.tag] = dict(
            pair=rule.pair, timezone=rule.zone, open_local=rule.start.isoformat(),
            close_local=rule.exit.isoformat(), stop_pct=100 * rule.stop, exposure_multiple=rule.multiple,
            switch_window=rule.window, switch_net_bps=score,
            allowed_as_of_history=len(book) < rule.window or score > 0, shadow_results=list(book),
        )
    return dict(
        created_utc=datetime.now(timezone.utc).isoformat(), history_through_utc=through.isoformat(),
        historical_feeds=audit, portfolio_usd_at_launch=1500, monthly_contribution_usd=1500,
        commission_usd_per_100k_round_trip=COMMISSION * 100_000, max_order_units=10_000_000,
        source_broker="OANDA practice", benchmark="SPY total return using State Street NAV and distributions",
        rules=rules, requires_fresh_bid_ask_history=True,
    )


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    sub = parser.add_subparsers(dest="command", required=True)
    historical = sub.add_parser("seed")
    historical.add_argument("--data", type=Path, default=DATA_ROOT)
    historical.add_argument("--output", type=Path, required=True)
    account = sub.add_parser("check-account")
    account.add_argument("--env", type=Path, default=Path(".env.oanda"))
    args = parser.parse_args()
    try:
        if args.command == "seed":
            result = seed(args.data)
            args.output.parent.mkdir(parents=True, exist_ok=True)
            with args.output.open("x") as output:
                json.dump(result, output, indent=2)
                output.write("\n")
            print("History validated through", result["history_through_utc"])
            for tag, rule in result["rules"].items():
                print(tag, rule["switch_window"], f"{rule['switch_net_bps']:+.3f} bps",
                      "enabled" if rule["allowed_as_of_history"] else "paused")
        else:
            print(json.dumps(check_account(args.env), indent=2))
    except (OSError, ValueError, KeyError) as error:
        sys.exit(str(error))


if __name__ == "__main__":
    main()
