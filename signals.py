"""Forex signal alerts for GBPUSD and EURUSD on the 15-minute chart.

Runs on a schedule (GitHub Actions). Three checks each vote BUY, SELL or nothing
on the candle that just closed:
  1. crossover:  the 10 and 30 EMAs (exponential moving averages) cross
  2. trend line: the line through the last 100 candles slopes up (buy) or down (sell)
  3. candle:     it closes in that direction with a solid body
An alert is sent when at least MIN_CHECKS checks agree and none vote the other
way. To avoid repeats, it only alerts when the decision is new (different from
the previous candle's). It never places trades - you place them yourself.

If any checks contradict each other (one votes buy, another votes sell), there is
no alert at all.

Trade tracking: after an alert, the bot follows that "virtual" trade (entry = the
signal candle's close, with the stop-loss and take-profit shown in the alert). It
messages you when TP or SL is hit, and sends no new alert for THAT PAIR until the
trade has finished. The other pair keeps being watched. Open trades are remembered
in state.json, which the workflow saves.

Trend reversal: while a trade is open, if the trend line AND the EMAs both turn
against it, you get one warning for that trade.

Weekend summary: on Saturday (UTC) you get one message with the week's finished
trades: how many, how many won (TP) and how many lost (SL).

"Close all trades" button: a button sits at the bottom of your Telegram chat. After
you close your trades in MT5, tap it. On its next check (within about 15 minutes)
the bot stops tracking its open trades and goes back to looking for new setups.
The button does NOT close anything in MT5 - you close your real trades yourself.

Numbers you may want to change (stop-loss pips, take-profit pips, how many checks
must agree) live in settings.json - edit that small file, not this one:
  min_checks 1 -> any single check can trigger an alert (most alerts)
  min_checks 2 -> two checks must agree
  min_checks 3 -> all three must agree (fewest alerts)

Secrets (set in GitHub, never written in this file):
    TWELVEDATA_API_KEY, TELEGRAM_BOT_TOKEN, TELEGRAM_CHAT_ID
"""
import json
import os
import re
import sys
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime, timedelta, timezone



def load_settings():
    """Read settings.json (next to this file). Falls back to the defaults below,
    and says so in the log, if the file is missing or has a mistake."""
    path = os.path.join(os.path.dirname(os.path.abspath(__file__)), "settings.json")
    defaults = {"stop_loss_pips": 10, "take_profit_pips": 20, "min_checks": 1}
    try:
        with open(path) as f:
            user = json.load(f)
        merged = {**defaults, **user}
        if not (merged["stop_loss_pips"] > 0 and merged["take_profit_pips"] > 0 and merged["min_checks"] in (1, 2, 3)):
            raise ValueError("stop_loss_pips and take_profit_pips must be above 0, min_checks must be 1, 2 or 3")
    except FileNotFoundError:
        print("settings.json not found - using the default settings")
        return defaults
    except Exception as e:
        print(f"WARNING: settings.json has a problem ({e}) - using the default settings")
        return defaults
    return merged


def _num(x):
    return int(x) if float(x) == int(float(x)) else float(x)


SETTINGS = load_settings()

PAIRS = ["GBPUSD", "EURUSD"]          # GBPUSD first (main pair)
MIN_CHECKS = int(SETTINGS["min_checks"])   # how many of the 3 checks must agree
INTERVAL_MIN = 15
FAST_MA, SLOW_MA = 10, 30
TREND_LOOKBACK = 100
TREND_MIN_SLOPE_PIPS = 0.1            # trend line must slope at least this much
CANDLE_MIN_BODY_RATIO = 0.5           # signal candle body: at least half of its range...
CANDLE_MIN_BODY_PIPS = 1.0            # ...and at least this many pips
STOP_LOSS_PIPS, TAKE_PROFIT_PIPS = _num(SETTINGS["stop_loss_pips"]), _num(SETTINGS["take_profit_pips"])
LOTS = 0.01
MAX_AGE_MIN = 14                      # only alert on a candle that just closed
MAX_HOURS_OPEN = 48                   # stop tracking a trade that hit neither TP nor SL
STATE_FILE = "state.json"


def pip_size(pair):
    return 0.01 if pair.endswith("JPY") else 0.0001


# ---------- Prices ----------

def fetch_candles(pair, outputsize=None):
    """Return [(candle_start_utc, open, high, low, close), ...], oldest first."""
    query = urllib.parse.urlencode({
        "symbol": pair[:3] + "/" + pair[3:],
        "interval": "15min",
        "outputsize": outputsize or MAX_HOURS_OPEN * 4 + 10,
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


# ---------- Remembering the open trade ----------

def load_state():
    try:
        with open(STATE_FILE) as f:
            state = json.load(f)
        if not isinstance(state.get("open"), dict) or "pair" in state["open"]:
            state["open"] = {}
        state.setdefault("history", [])
        state.setdefault("last_summary", None)
        state.setdefault("tg_offset", None)
        return state
    except (OSError, ValueError):
        return {"open": {}, "history": [], "last_summary": None, "tg_offset": None}


def record_finish(state, pair, side, result, now):
    """Remember a finished trade (TP, SL, EXPIRED or MANUAL) for the weekend summary."""
    keep_from = now - timedelta(days=28)
    state["history"] = [h for h in state["history"] if datetime.fromisoformat(h["closed_at"]) >= keep_from]
    state["history"].append({"pair": pair, "side": side, "result": result, "closed_at": now.isoformat()})


def save_state(state):
    with open(STATE_FILE, "w") as f:
        json.dump(state, f, indent=1)


def trade_result(trade, candles, now):
    """'TP', 'SL', 'EXPIRED' or None for an open trade, from candles that started
    after it opened. If one candle touches both levels, SL is assumed (cautious)."""
    opened_at = datetime.fromisoformat(trade["opened_at"])
    for start, o, h, l, c in candles:
        if start < opened_at:
            continue
        if trade["side"] == "buy":
            hit_sl, hit_tp = l <= trade["sl"], h >= trade["tp"]
        else:
            hit_sl, hit_tp = h >= trade["sl"], l <= trade["tp"]
        if hit_sl:
            return "SL"
        if hit_tp:
            return "TP"
    if now - opened_at > timedelta(hours=MAX_HOURS_OPEN):
        return "EXPIRED"
    return None


def trend_reversed(trade, candles, pip):
    """True when the trend line AND the EMAs both point against the trade."""
    if len(candles) < max(SLOW_MA + 2, TREND_LOOKBACK + 1):
        return False
    closes = [c[4] for c in candles]
    slope_pips = trend_slope(closes) / pip
    fast, slow = ema_values(closes, FAST_MA)[-1], ema_values(closes, SLOW_MA)[-1]
    if trade["side"] == "buy":
        return slope_pips <= -TREND_MIN_SLOPE_PIPS and fast < slow
    return slope_pips >= TREND_MIN_SLOPE_PIPS and fast > slow


# ---------- The three checks ----------

def ema_values(values, n):
    """Exponential moving average, seeded with the simple average of the first n values.
    Returns one value per candle from the n-th onwards."""
    k = 2 / (n + 1)
    e = sum(values[:n]) / n
    out = [e]
    for v in values[n:]:
        e = v * k + e * (1 - k)
        out.append(e)
    return out


def crossover(closes):
    """'buy' / 'sell' when the fast EMA crosses the slow EMA on the last candle."""
    f_prev, f_now = ema_values(closes, FAST_MA)[-2:]
    s_prev, s_now = ema_values(closes, SLOW_MA)[-2:]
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


def candle_ok(side, o, h, l, c, pip):
    """The candle must close in the side's direction with a solid body.
    Returns (ok, body as a share of the candle's range)."""
    rng, body = h - l, abs(c - o)
    ratio = body / rng if rng > 0 else 0.0
    right_way = c > o if side == "buy" else c < o
    ok = right_way and ratio >= CANDLE_MIN_BODY_RATIO and body / pip >= CANDLE_MIN_BODY_PIPS
    return ok, ratio


def decide(candles, pip, min_checks=None):
    """Votes of the three checks on the last candle.
    Returns (side or None, votes, trend slope in pips/candle, body ratio)."""
    min_checks = MIN_CHECKS if min_checks is None else min_checks
    closes = [c[4] for c in candles]
    _, o, h, l, c = candles[-1]
    slope_pips = trend_slope(closes) / pip
    if slope_pips >= TREND_MIN_SLOPE_PIPS:
        trend = "buy"
    elif slope_pips <= -TREND_MIN_SLOPE_PIPS:
        trend = "sell"
    else:
        trend = None
    candle, ratio = None, (abs(c - o) / (h - l) if h > l else 0.0)
    for side in ("buy", "sell"):
        if candle_ok(side, o, h, l, c, pip)[0]:
            candle = side
    votes = {"crossover": crossover(closes), "trend": trend, "candle": candle}
    buys = sum(1 for v in votes.values() if v == "buy")
    sells = sum(1 for v in votes.values() if v == "sell")
    side = None
    if buys >= min_checks and sells == 0:
        side = "buy"
    elif sells >= min_checks and buys == 0:
        side = "sell"
    return side, votes, slope_pips, ratio


# ---------- Telegram ----------

CLOSE_BUTTON = "Close all trades"


def get_button_presses(offset):
    """Read new messages sent to the bot. Only messages from YOUR chat count.
    Returns (list of lower-cased texts, next offset to remember)."""
    token, chat = os.environ["TELEGRAM_BOT_TOKEN"], os.environ["TELEGRAM_CHAT_ID"]
    fields = {"timeout": 0, "allowed_updates": json.dumps(["message"])}
    if offset is not None:
        fields["offset"] = offset
    url = f"https://api.telegram.org/bot{token}/getUpdates?" + urllib.parse.urlencode(fields)
    with urllib.request.urlopen(url, timeout=20) as r:
        data = json.load(r)
    texts, next_offset = [], offset
    for u in data.get("result", []):
        next_offset = u["update_id"] + 1
        msg = u.get("message") or {}
        if str(msg.get("chat", {}).get("id")) == str(chat):
            texts.append((msg.get("text") or "").strip().lower())
    return texts, next_offset


def send(text):
    """Send a Telegram message. Numbers wrapped in <code>...</code> show in monospace,
    and tapping them in Telegram copies them."""
    token, chat = os.environ["TELEGRAM_BOT_TOKEN"], os.environ["TELEGRAM_CHAT_ID"]
    url = f"https://api.telegram.org/bot{token}/sendMessage"
    keyboard = json.dumps({"keyboard": [[{"text": CLOSE_BUTTON}]], "resize_keyboard": True, "is_persistent": True})

    def post(fields):
        body = urllib.parse.urlencode(fields).encode()
        with urllib.request.urlopen(url, data=body, timeout=20) as r:
            r.read()

    try:
        post({"chat_id": chat, "text": text, "parse_mode": "HTML", "reply_markup": keyboard})
    except urllib.error.HTTPError as e:
        if e.code != 400:
            raise
        # formatting was rejected: send the same message as plain text
        post({"chat_id": chat, "text": re.sub(r"</?code>", "", text), "reply_markup": keyboard})


def build_message(pair, side, close, closed_at, slope_pips, ratio, votes):
    """Alert text. Votes: crossover = EMA crossover, trend = trend line, candle = candle strength."""
    pip = pip_size(pair)
    dec = 3 if pair.endswith("JPY") else 5
    sign = 1 if side == "buy" else -1
    sl = close - sign * STOP_LOSS_PIPS * pip
    tp = close + sign * TAKE_PROFIT_PIPS * pip
    icon = "🟢 BUY" if side == "buy" else "🔴 SELL"
    agree = sum(1 for v in votes.values() if v == side)
    return (
        f"{icon} {pair}\n"
        f"({agree} of 3 checks)\n"
        f"15m candle closed {closed_at:%H:%M} UTC\n"
        f"Entry about {close:.{dec}f}\n"
        f"Stop-loss <code>{sl:.{dec}f}</code> ({STOP_LOSS_PIPS} pips)\n"
        f"Take-profit <code>{tp:.{dec}f}</code> ({TAKE_PROFIT_PIPS} pips)\n"
        f"Ephraim I will message you when it touches the TP or SL"
    )


def build_result_message(trade, result):
    pair, side = trade["pair"], trade["side"].upper()
    dec = 3 if pair.endswith("JPY") else 5
    pip = pip_size(pair)   # pips come from the trade's own prices, so older trades stay correct
    tp_pips = round(abs(trade["tp"] - trade["entry"]) / pip, 1)
    sl_pips = round(abs(trade["sl"] - trade["entry"]) / pip, 1)
    tp_pips, sl_pips = _num(tp_pips), _num(sl_pips)
    if result == "TP":
        head = f"✅ TP hit: {pair} {side} (+{tp_pips} pips)"
    elif result == "SL":
        head = f"❌ SL hit: {pair} {side} (-{sl_pips} pips)"
    else:
        head = f"⏹ {pair} {side} reached neither TP nor SL in {MAX_HOURS_OPEN} hours - no longer tracking it"
    return (
        f"{head}\n"
        f"Entry <code>{trade['entry']:.{dec}f}</code> | SL <code>{trade['sl']:.{dec}f}</code> | TP <code>{trade['tp']:.{dec}f}</code>\n"
        f"Based on the alert's prices and 15m candles, so your real fills may differ. "
        f"New {pair} alerts are open again."
    )


def build_reversal_message(trade):
    return (
        f"⚠️ Trend reversal on {trade['pair']}\n"
        f"The trend line and the EMAs now both point against your {trade['side'].upper()}.\n"
        f"Worth checking your trade. I'm still tracking its TP and SL."
    )


def build_weekly_message(history, week_start, still_open):
    done = [h for h in history if datetime.fromisoformat(h["closed_at"]) >= week_start]
    won = sum(1 for h in done if h["result"] == "TP")
    lost = sum(1 for h in done if h["result"] == "SL")
    manual = sum(1 for h in done if h["result"] == "MANUAL")
    expired = len(done) - won - lost - manual
    lines = ["📊 Weekly summary",
             f"Trades finished: {len(done)}",
             f"Won (TP): {won}",
             f"Lost (SL): {lost}"]
    if manual:
        lines.append(f"Closed by you: {manual}")
    if expired:
        lines.append(f"Expired (no TP or SL): {expired}")
    if still_open:
        lines.append(f"Still open: {still_open}")
    return "\n".join(lines)


def main():
    now = datetime.now(timezone.utc)
    state = load_state()
    open_trades = state["open"]          # pair -> trade being tracked
    changed = False
    errors = 0
    if os.environ.get("GITHUB_EVENT_NAME") == "workflow_dispatch":
        try:
            send("✅ Test: your forex signal bot is connected and can message you.")
        except Exception as e:
            print(f"Telegram test failed: {e}")
            errors += 1

    # 0) the "Close all trades" button
    try:
        texts, next_offset = get_button_presses(state.get("tg_offset"))
        if next_offset != state.get("tg_offset"):
            state["tg_offset"] = next_offset
            changed = True
        if any(t in (CLOSE_BUTTON.lower(), "/closeall") for t in texts):
            count = len(open_trades)
            for p, tr in list(open_trades.items()):
                record_finish(state, p, tr["side"], "MANUAL", now)
            open_trades.clear()
            changed = True
            if count:
                send(f"🔄 Done. I stopped tracking {count} trade{'s' if count != 1 else ''}. "
                     f"I'm looking for new setups again. (Close your real trades in MT5 yourself.)")
            else:
                send("🔄 I wasn't tracking any trade. I'm looking for new setups.")
            print(f"Close all trades button pressed - stopped tracking {count}")
    except Exception as e:
        print(f"Could not read Telegram button presses - {e}")

    for pair in PAIRS:
        try:
            candles = completed(fetch_candles(pair), now)

            # 1) follow this pair's open trade, if any
            trade = open_trades.get(pair)
            if trade:
                result = trade_result(trade, candles, now)
                if not result:
                    fresh = bool(candles) and now - (candles[-1][0] + timedelta(minutes=INTERVAL_MIN)) <= timedelta(minutes=MAX_AGE_MIN)
                    if fresh and not trade.get("warned") and trend_reversed(trade, candles, pip_size(pair)):
                        send(build_reversal_message(trade))
                        trade["warned"] = True
                        changed = True
                        print(f"{pair}: sent a trend reversal warning")
                    else:
                        print(f"{pair}: tracking the open {trade['side']} - no TP or SL yet")
                    continue  # no new alerts for this pair until it finishes
                send(build_result_message(trade, result))
                print(f"{pair}: {result} - trade finished")
                del open_trades[pair]
                record_finish(state, pair, trade["side"], result, now)
                changed = True

            # 2) look for a new setup on this pair
            if len(candles) < max(SLOW_MA + 2, TREND_LOOKBACK + 1):
                print(f"{pair}: not enough price data yet")
                continue
            start, o, h, l, close = candles[-1]
            closed_at = start + timedelta(minutes=INTERVAL_MIN)
            if now - closed_at > timedelta(minutes=MAX_AGE_MIN):
                print(f"{pair}: latest candle is old (market closed?) - nothing to check")
                continue
            pip = pip_size(pair)
            side, votes, slope_pips, ratio = decide(candles, pip)
            prev_side = decide(candles[:-1], pip)[0]
            if side and side != prev_side:
                send(build_message(pair, side, close, closed_at, slope_pips, ratio, votes))
                print(f"{pair}: sent {side.upper()} alert")
                sign = 1 if side == "buy" else -1
                open_trades[pair] = {
                    "pair": pair, "side": side, "entry": close,
                    "sl": close - sign * STOP_LOSS_PIPS * pip,
                    "tp": close + sign * TAKE_PROFIT_PIPS * pip,
                    "opened_at": closed_at.isoformat(),
                }
                changed = True
            elif side:
                print(f"{pair}: {side} still holds - already alerted on the previous candle")
            else:
                print(f"{pair}: no alert ({votes})")
        except Exception as e:
            print(f"{pair}: error - {e}")
            errors += 1

    # weekend summary: once, on Saturday or Sunday (UTC)
    if now.weekday() >= 5:
        week_id = "%d-W%02d" % now.isocalendar()[:2]
        if state.get("last_summary") != week_id:
            try:
                week_start = (now - timedelta(days=now.weekday())).replace(hour=0, minute=0, second=0, microsecond=0)
                send(build_weekly_message(state["history"], week_start, len(open_trades)))
                state["last_summary"] = week_id
                changed = True
                print("Sent the weekend summary")
            except Exception as e:
                print(f"Weekend summary error - {e}")
                errors += 1

    if changed:
        save_state(state)
    sys.exit(1 if errors else 
