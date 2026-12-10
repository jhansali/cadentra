"""U.S. retail margin model for the scheduled forex shorts."""


OANDA_US_RATES = {"USDJPY": .05, "EURUSD": .02}


def margin_fill(bars, signal, equity, units, commission, rate):
    """Check collateral for a short and liquidate at the modeled closing side."""
    usd_base = signal["pair"] == "USDJPY"
    if signal["direction"] != -1:
        raise ValueError("The forex margin model expects a short order")
    entry = signal["entry"]
    balance = equity - units * commission
    closing, conversion = bars["ask"], bars["bid"]
    times = closing["timestamp"]
    start = int(times.searchsorted(signal["entry_ms"]))
    end = int(times.searchsorted(signal["exit_bar_ms"]))

    def conditions(close_px, base_px):
        # USD/JPY already has USD notional. Convert EUR/USD collateral at the bid.
        margin = units * rate * (1 if usd_base else base_px)
        nav = balance - units * (close_px - entry) / (close_px if usd_base else 1)
        return nav, margin

    nav, margin = conditions(float(closing["open"][start]), entry)
    result = dict(margin_rate=rate, entry_margin_usd=margin, entry_margin_fraction=margin / equity,
                  entry_available_margin_usd=nav-margin, margin_call=False, peak_closeout_pct=0.0)
    if nav <= 0 or nav < margin:
        return dict(result, entry_rejected=True, reason="insufficient_margin")

    def monitor(close_px, base_px):
        nav, margin = conditions(close_px, base_px)
        pct = 50 * margin / nav if nav > 0 else 100.0
        result["peak_closeout_pct"] = max(result["peak_closeout_pct"], pct)
        result["margin_call"] |= nav <= margin
        return nav <= .5 * margin

    for i in range(start, end+1):
        close_open, base_open = float(closing["open"][i]), float(conversion["open"][i])
        if monitor(close_open, base_open):
            return dict(result, reason="liquidation_at_open", exit=close_open, exit_bar_ms=int(times[i]))
        if i == end and signal["reason"] == "clock":
            break
        # Cap the adverse path at the stop unless the position gapped through it
        # at the open. A conversion bar high bounds intrabar margin use.
        if i == end and signal["reason"] == "stop_gap":
            break
        extreme = float(closing["high"][i])
        adverse = min(extreme, signal["stop"])
        base_high = float(conversion["high"][i])
        base_bound = min(base_high, adverse)
        if monitor(adverse, base_bound):
            return dict(result, reason="liquidation_intrabar", exit=extreme,
                        exit_bar_ms=int(times[i]))
    return result
