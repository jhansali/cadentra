"""Read and execute only against OANDA's practice REST host."""

import json
from urllib.error import HTTPError, URLError
from urllib.request import Request, build_opener

import numpy as np

from .forex_practice import PRACTICE_HOST, NoRedirect, practice_credentials


class PracticeUnavailable(RuntimeError):
    pass


class Practice:
    def __init__(self, env):
        self.account, self.token = practice_credentials(env)
        self.opener = build_opener(NoRedirect())

    def request(self, path, data=None, method="GET", *, allow_missing=False):
        post = None if data is None else json.dumps(data).encode()
        request = Request(PRACTICE_HOST + "/v3/" + path, data=post, method=method,
                          headers={"Authorization": f"Bearer {self.token}",
                                   "Content-Type": "application/json", "Accept-Datetime-Format": "UNIX"})
        try:
            with self.opener.open(request, timeout=8) as response:
                return json.load(response)
        except HTTPError as error:
            if method == "GET" and allow_missing and error.code == 404:
                return None
            if method == "POST" and error.code == 400:
                try:
                    result = json.load(error)
                except (ValueError, OSError):
                    result = {}
                if "orderRejectTransaction" in result:
                    return {"orderRejectTransaction": result["orderRejectTransaction"]}
            raise PracticeUnavailable(f"Practice API HTTP {error.code}") from None
        except (URLError, TimeoutError, OSError, ValueError):
            raise PracticeUnavailable("Practice API response unavailable") from None

    def account_view(self):
        result = self.request(f"accounts/{self.account}")
        return result["account"] | {"lastTransactionID": result["lastTransactionID"]}

    def instruments(self):
        return {row["name"]: row for row in self.request(f"accounts/{self.account}/instruments")["instruments"]}

    def quote(self, instrument):
        prices = self.request(f"accounts/{self.account}/pricing?instruments={instrument}")["prices"]
        if len(prices) != 1 or prices[0]["instrument"] != instrument:
            raise PracticeUnavailable("Practice quote for requested instrument unavailable")
        return prices[0]

    def candles(self, instrument, start, end):
        received = self.request(
            f"instruments/{instrument}/candles?price=BA&granularity=M5"
            f"&from={int(start.timestamp())}&to={int(end.timestamp())}&smooth=false"
        )["candles"]
        rows = [row for row in received if row["complete"]]
        times = np.array([round(float(row["time"]) * 1000) for row in rows], dtype="int64")
        if not len(times) or np.any(np.diff(times) <= 0) or np.any(times % 300_000):
            raise PracticeUnavailable("Practice candle history is empty or unordered")
        prices = {
            side: {name: np.array([float(row[side][key]) for row in rows])
                   for name, key in (("open", "o"), ("high", "h"), ("low", "l"), ("close", "c"))}
            for side in ("bid", "ask")
        }
        for side in prices.values():
            o, h, low, c = [side[k] for k in ("open", "high", "low", "close")]
            if (np.any(~np.isfinite(o+h+low+c)) or np.any(low <= 0)
                    or np.any(h < np.maximum(o, c)) or np.any(low > np.minimum(o, c))):
                raise PracticeUnavailable("Invalid practice candle prices")
            side["timestamp"] = times
        if any(np.any(prices["bid"][key] > prices["ask"][key]) for key in ("open", "close")):
            raise PracticeUnavailable("Crossed practice candle sides")
        return prices

    def enter(self, params):
        return self.request(f"accounts/{self.account}/orders", {"order": params}, "POST")

    def _by_identifier(self, kind, identifier):
        if not (identifier.isdecimal() or (identifier.startswith("@hyb-") and identifier[5:].isalnum())):
            raise ValueError(f"Invalid local {kind} identifier")
        result = self.request(f"accounts/{self.account}/{kind}s/{identifier}", allow_missing=True)
        return result[kind] if result else None

    def trade(self, identifier):
        return self._by_identifier("trade", identifier)

    def order(self, identifier):
        return self._by_identifier("order", identifier)

    def transactions_since(self, transaction_id):
        if not transaction_id.isdecimal():
            raise ValueError("Invalid practice transaction checkpoint")
        return self.request(f"accounts/{self.account}/transactions/sinceid?id={transaction_id}")

    def transaction_summary(self, start, end):
        return self.request(f"accounts/{self.account}/transactions"
                            f"?from={int(start.timestamp())}&to={int(end.timestamp())}")

    def close(self, identifier):
        if not identifier.isdecimal():
            raise ValueError("Invalid practice trade ID")
        return self.request(f"accounts/{self.account}/trades/{identifier}/close", {"units": "ALL"}, "PUT")
