"""Forex signal alerts: moving-average crossover confirmed by a trend line.

Runs on a schedule (GitHub Actions). It checks the latest finished 15-minute
candle for each pair and sends a Telegram message when there is a BUY or SELL
signal. It never places trades - you place them yourself.

Three checks must all agree before an alert is sent (15-minute chart only):
  1. 10/30 moving-average crossover on the candle that just closed
  2. a trend line over the last 100 candles sloping the same way
  3. the signal candle closes in that direction with a solid body

Secrets (set in GitHub, never written in this file):
    TWELVEDATA_API_KEY, TELEGRAM_BOT_TOKEN, TELEGRAM_CHAT_ID
"""
import json
import os
import sys
import urllib.parse
import urllib.request
from datetime import datetime, timedelta, timezone

PAIRS = ["GBPUSD", "EURUSD"]          # GBPUSD first (main pair)
INTERVAL_MIN = 15
FAST_MA, SLOW_MA = 10, 30
TREND_LOOKBACK = 100
TREND_MIN_SLOPE_PIPS = 0.1            # trend line must slope at least this much
CANDLE_MIN_BODY_RATIO = 0.5           # signal candle body: at least half of its range...
CANDLE_MIN_BODY_PIPS = 1.0            # ...and at least this many pips
STOP_LOSS_PIPS, TAKE_PROFIT_PIPS = 20, 40
LOTS = 0.01
MAX_AGE_MIN = 14                      # only alert on a candle that just closed


def pip_size(pair):
    return 0.01 if pair.endswith("JPY") else 0.0001


# ---------- Prices ----------

def fetch_candles(pair):
    """Return [(candle_start_utc, open, high, low, close), ...], oldest first."""
    query = urllib.parse.urlencode({
        "symbol": pair[:3] + "/" + pair[3:],
        "interval": "15min",
        "outputsize": TREND_LOOKBACK + 20,
        "timezone": "UTC",
        "order": "ASC",
        "apikey": os.environ["TWELVEDATA_API_KEY"],
    })
    with urllib.request.urlopen("https://api.twelvedata.com/time_series?" + query, timeout=20) as r:
        data = json.load(r)
    if data.get("status") == "error" or "values" not in data:
        raise RuntimeError(f"Price data error for {pair}: {data.get('message', 'no values returned')}")
    candles = []
    for v in data["values"]:
        start = datetime.strptime(v["datetime"], "%Y-%m-%d %H:%M:%S").replace(tzinfo=timezone.utc)
        candles.append((start, float(v["open"]), float(v["high"]), float(v["low"]), float(v["close"])))
    candles.sort()
    return candles


def completed(candles, now):
    """Drop the candle that is still forming."""
    cutoff = now - timedelta(minutes=INTERVAL_MIN)
    return [c for c in candles if c[0] <= cutoff]


# ---------- Strategy: crossover confirmed by trend line ----------

def sma(values, n, offset=0):
    end = len(values) - offset
    return sum(values[end - n:end]) / n


def crossover(closes):
    f_now, s_now = sma(closes, FAST_MA), sma(closes, SLOW_MA)
    f_prev, s_prev = sma(closes, FAST_MA, 1), sma(closes, SLOW_MA, 1)
    if f_prev <= s_prev and f_now > s_now:
        return "buy"
    if f_prev >= s_prev and f_now < s_now:
        return "sell"
    return None


def trend_slope(closes):
    """Least-squares trend line through the last TREND_LOOKBACK closes (price per candle)."""
    n = TREND_LOOKBACK
    ys = closes[-n:]
    x_mean, y_mean = (n - 1) / 2, sum(ys) / n
    num = sum((x - x_mean) * (y - y_mean) for x, y in enumerate(ys))
    den = sum((x - x_mean) ** 2 for x in range(n))
    return num / den


def decide(closes, pip):
    """Return (side or None, trend slope in pips per candle)."""
    slope_pips = trend_slope(closes) / pip
    side = crossover(closes)
    if side == "buy" and slope_pips >= TREND_MIN_SLOPE_PIPS:
        return "buy", slope_pips
    if side == "sell" and slope_pips <= -TREND_MIN_SLOPE_PIPS:
        return "sell", slope_pips
    if side:
        print(f"  skipped {side}: trend line ({slope_pips:+.2f} pips/candle) disagrees")
    return None, slope_pips


def candle_ok(side, o, h, l, c, pip):
    """The signal candle must close in the signal's direction with a solid body.
    Returns (ok, body as a share of the candle's range)."""
    rng, body = h - l, abs(c - o)
    ratio = body / rng if rng > 0 else 0.0
    right_way = c > o if side == "buy" else c < o
    ok = right_way and ratio >= CANDLE_MIN_BODY_RATIO and body / pip >= CANDLE_MIN_BODY_PIPS
    return ok, ratio


# ---------- Telegram ----------

def send(text):
    token, chat = os.environ["TELEGRAM_BOT_TOKEN"], os.environ["TELEGRAM_CHAT_ID"]
    body = urllib.parse.urlencode({"chat_id": chat, "text": text}).encode()
    with urllib.request.urlopen(f"https://api.telegram.org/bot{token}/sendMessage", data=body, timeout=20) as r:
        r.read()


def build_message(pair, side, close, closed_at, slope_pips, body_ratio):
    pip = pip_size(pair)
    dec = 3 if pair.endswith("JPY") else 5
    sign = 1 if side == "buy" else -1
    sl = close - sign * STOP_LOSS_PIPS * pip
    tp = close + sign * TAKE_PROFIT_PIPS * pip
    icon = "🟢 BUY" if side == "buy" else "🔴 SELL"
    return (
        f"{icon} {pair}\n"
        f"15m candle closed {closed_at:%H:%M} UTC\n"
        f"Entry about {close:.{dec}f} (use the live price)\n"
        f"Stop-loss {sl:.{dec}f} ({STOP_LOSS_PIPS} pips)\n"
        f"Take-profit {tp:.{dec}f} ({TAKE_PROFIT_PIPS} pips)\n"
        f"Size {LOTS} lots\n"
        f"Trend line: {'up' if slope_pips > 0 else 'down'} ({slope_pips:+.2f} pips/candle)\n"
        f"Signal candle: strong (body {body_ratio:.0%} of its range)"
    )


def main():
    now = datetime.now(timezone.utc)
    errors = 0
    if os.environ.get("GITHUB_EVENT_NAME") == "workflow_dispatch":
        try:
            send("✅ Test: your forex signal bot is connected and can message you.")
        except Exception as e:
            print(f"Telegram test failed: {e}")
            errors += 1
    for pair in PAIRS:
        try:
            candles = completed(fetch_candles(pair), now)
            if len(candles) < max(SLOW_MA + 1, TREND_LOOKBACK):
                print(f"{pair}: not enough price data yet")
                continue
            start, o, h, l, close = candles[-1]
            closed_at = start + timedelta(minutes=INTERVAL_MIN)
            if now - closed_at > timedelta(minutes=MAX_AGE_MIN):
                print(f"{pair}: latest candle is old (market closed?) - nothing to check")
                continue
            side, slope_pips = decide([c[4] for c in candles], pip_size(pair))
            if side:
                strong, body_ratio = candle_ok(side, o, h, l, close, pip_size(pair))
                if not strong:
                    print(f"{pair}: {side} signal skipped - signal candle is weak (body {body_ratio:.0%} of range)")
                    continue
                send(build_message(pair, side, close, closed_at, slope_pips, body_ratio))
                print(f"{pair}: sent {side.upper()} alert")
            else:
                print(f"{pair}: no signal (trend {slope_pips:+.2f} pips/candle)")
        except Exception as e:
            print(f"{pair}: error - {e}")
            errors += 1
    sys.exit(1 if errors else 0)


if __name__ == "__main__":
    main()
