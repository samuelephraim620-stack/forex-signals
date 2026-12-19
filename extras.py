"""Extra helpers for signals.py: weekend block, break-even alert, near-stop-loss warning."""
import json
import os
from datetime import datetime, timedelta


def _settings():
    path = os.path.join(os.path.dirname(os.path.abspath(__file__)), "settings.json")
    try:
        with open(path) as f:
            s = json.load(f)
    except Exception:
        s = {}

    def num(key, default):
        try:
            v = float(s.get(key, default))
            return v if v >= 0 else default
        except (TypeError, ValueError):
            return default

    return num("breakeven_pips", 10), num("warn_pips", 3)


BREAKEVEN_PIPS, WARN_PIPS = _settings()   # 0 switches that feature off


def _n(x):
    return int(x) if float(x) == int(float(x)) else float(x)


def market_open(now):
    """Forex is closed from Friday 21:00 UTC to Sunday 22:00 UTC (a little extra margin)."""
    wd, hour = now.weekday(), now.hour
    if wd == 4 and hour >= 21:
        return False
    if wd == 5:
        return False
    if wd == 6 and hour < 22:
        return False
    return True


def trade_result(trade, candles, now, pip, max_hours=48, interval_min=15):
    """Walk the candles after the trade opened.
    Returns (result, events). result: 'TP', 'SL', 'BE' (stopped at your entry after
    break-even), 'EXPIRED' or None. events: 'BE' / 'NEAR_SL' when the trade has just
    reached that point (the trade dict is updated so each happens only once).
    If one candle touches both TP and SL, SL is assumed."""
    opened_at = datetime.fromisoformat(trade["opened_at"])
    be_from = datetime.fromisoformat(trade["be_from"]) if trade.get("be_from") else None
    entry, side = trade["entry"], trade["side"]
    events = []
    for start, o, h, l, c in candles:
        if start < opened_at:
            continue
        moved = be_from is not None and start >= be_from
        sl = entry if moved else trade["sl"]
        if side == "buy":
            hit_sl, hit_tp = l <= sl, h >= trade["tp"]
            gain, near = (h - entry) / pip, (l - sl) / pip
        else:
            hit_sl, hit_tp = h >= sl, l <= trade["tp"]
            gain, near = (entry - l) / pip, (sl - h) / pip
        if hit_sl:
            return ("BE" if moved else "SL"), events
        if hit_tp:
            return "TP", events
        if be_from is None:
            if WARN_PIPS and not trade.get("warned_sl") and near <= WARN_PIPS:
                trade["warned_sl"] = True
                events.append("NEAR_SL")
            if BREAKEVEN_PIPS and gain >= BREAKEVEN_PIPS:
                be_from = start + timedelta(minutes=interval_min)
                trade["be_from"] = be_from.isoformat()
                events.append("BE")
    if now - opened_at > timedelta(hours=max_hours):
        return "EXPIRED", events
    return None, events


def build_be_message(trade, dec):
    return (
        f"🔒 Break-even time: {trade['pair']} is +{_n(BREAKEVEN_PIPS)} pips in profit.\n"
        f"Move your stop-loss to your entry <code>{trade['entry']:.{dec}f}</code>.\n"
        f"I'm now treating your entry as the stop."
    )


def build_near_sl_message(trade, dec):
    return (
        f"⚠️ {trade['pair']} is within {_n(WARN_PIPS)} pips of your stop-loss "
        f"<code>{trade['sl']:.{dec}f}</code>.\n"
        f"Price can reach it before my next check."
    )
    
