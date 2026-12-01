import os
import json
import logging
import asyncio
from datetime import datetime, timedelta, timezone
from zoneinfo import ZoneInfo

import requests
from telegram import Update
from telegram.ext import Application, CommandHandler, ContextTypes
from telegram.request import HTTPXRequest

# ============================================================
# Forex ICT Signal Bot — 1H Support/Resistance + 5M entry
# Signals only. No automatic trade execution.
# ============================================================

TOKEN = os.getenv("BOT_TOKEN")
if not TOKEN:
    raise RuntimeError("BOT_TOKEN environment variable is missing.")

SYMBOLS = {"EUR/USD": "EURUSD=X", "GBP/JPY": "GBPJPY=X"}
QATAR = ZoneInfo("Asia/Qatar")
UTC = timezone.utc

RISK_PERCENT = 1.0
REWARD_RISK = 2.0
TRADING_START_HOUR = 2
TRADING_END_HOUR = 23
DAILY_REPORT_HOUR = 23
DAILY_REPORT_MINUTE = 30

# Strategy tuning
SR_LOOKBACK_1H = 80
SWING_SIDE_BARS = 2
SR_TOLERANCE_PERCENT = 0.20
MAX_SR_DISTANCE_PERCENT = 0.50
LIQUIDITY_LOOKBACK_5M = 25
CHOCH_LOOKBACK_5M = 6
SL_BUFFER_PERCENT = 0.01

DATA_URL = "https://query1.finance.yahoo.com/v8/finance/chart/{}"
NEWS_URL = "https://nfs.faireconomy.media/ff_calendar_thisweek.json"
TRADES_FILE = "trades.json"

logging.basicConfig(
    format="%(asctime)s | %(levelname)s | %(message)s",
    level=logging.INFO,
)
logger = logging.getLogger("forex_ict_bot")

CHAT_IDS = set()
LAST_SIGNALS = {}
NEWS_CACHE = {"checked": None, "events": None}
LAST_REPORT_DATE = None


# ------------------------- MARKET DATA ----------------------

def get_candles(symbol, interval):
    params = {"range": "60d", "interval": interval}
    response = requests.get(
        DATA_URL.format(symbol),
        params=params,
        headers={"User-Agent": "Mozilla/5.0"},
        timeout=20,
    )
    response.raise_for_status()
    payload = response.json()
    result = payload.get("chart", {}).get("result")
    if not result:
        raise ValueError(f"Yahoo Finance returned no {interval} candle data.")

    item = result[0]
    timestamps = item.get("timestamp") or []
    quote = item.get("indicators", {}).get("quote", [{}])[0]
    minutes = {"5m": 5, "60m": 60}.get(interval)
    if minutes is None:
        raise ValueError(f"Unsupported interval: {interval}")

    candles = []
    for i, stamp in enumerate(timestamps):
        try:
            o, h = quote["open"][i], quote["high"][i]
            low, c = quote["low"][i], quote["close"][i]
            if None in (o, h, low, c):
                continue
            candles.append({
                "time": datetime.fromtimestamp(stamp, UTC),
                "open": float(o),
                "high": float(h),
                "low": float(low),
                "close": float(c),
            })
        except (IndexError, TypeError, ValueError):
            continue

    candles.sort(key=lambda x: x["time"])
    now = datetime.now(UTC)
    candles = [
        c for c in candles
        if c["time"] + timedelta(minutes=minutes) <= now
    ]
    minimum = 100 if interval == "5m" else 20
    if len(candles) < minimum:
        raise ValueError(
            f"Not enough completed {interval} candles ({len(candles)})."
        )
    return candles


# ------------------------- 1H SUPPORT / RESISTANCE ----------

def find_1h_levels(candles_1h, direction):
    """Return several nearby confirmed 1H swing levels, not just one."""
    history = candles_1h[-SR_LOOKBACK_1H:]
    if len(history) < SWING_SIDE_BARS * 2 + 3:
        return []

    current_price = history[-1]["close"]
    max_distance = current_price * MAX_SR_DISTANCE_PERCENT / 100
    levels = []

    for i in range(SWING_SIDE_BARS, len(history) - SWING_SIDE_BARS):
        candle = history[i]
        before = history[i - SWING_SIDE_BARS:i]
        after = history[i + 1:i + SWING_SIDE_BARS + 1]

        if direction == "BUY":
            is_swing = all(candle["low"] <= x["low"] for x in before + after)
            level = candle["low"]
            is_correct_side = level <= current_price
            level_type = "Support"
        else:
            is_swing = all(candle["high"] >= x["high"] for x in before + after)
            level = candle["high"]
            is_correct_side = level >= current_price
            level_type = "Resistance"

        if (
            is_swing
            and is_correct_side
            and abs(current_price - level) <= max_distance
        ):
            if not any(
                abs(existing["level"] - level)
                <= current_price * 0.00015
                for existing in levels
            ):
                levels.append({"level": level, "type": level_type})

    levels.sort(key=lambda x: abs(current_price - x["level"]))
    return levels[:8]


# ------------------------- 5M ICT HELPERS -------------------

def find_liquidity_sweep(candles, direction, levels):
    """Match a recent completed 5M liquidity sweep to any nearby 1H level."""
    if not levels:
        return None, None, None

    start = max(2, len(candles) - LIQUIDITY_LOOKBACK_5M - 1)
    current_price = candles[-1]["close"]
    tolerance = current_price * SR_TOLERANCE_PERCENT / 100

    for i in range(len(candles) - 2, start - 1, -1):
        prior = candles[max(0, i - LIQUIDITY_LOOKBACK_5M):i]
        if len(prior) < 5:
            continue
        candle = candles[i]

        if direction == "BUY":
            swept_level = min(x["low"] for x in prior)
            swept = candle["low"] < swept_level and candle["close"] > swept_level
            sweep_price = candle["low"]
        else:
            swept_level = max(x["high"] for x in prior)
            swept = candle["high"] > swept_level and candle["close"] < swept_level
            sweep_price = candle["high"]

        if not swept:
            continue

        matching_sr = min(levels, key=lambda x: abs(sweep_price - x["level"]))
        if abs(sweep_price - matching_sr["level"]) <= tolerance:
            return i, swept_level, matching_sr

    return None, None, None


def find_choch(candles, direction, sweep_index, lookback=CHOCH_LOOKBACK_5M):
    for i in range(sweep_index + 1, len(candles) - 1):
        prior = candles[max(sweep_index, i - lookback):i]
        if len(prior) < 2:
            continue
        if direction == "BUY" and candles[i]["close"] > max(x["high"] for x in prior):
            return i
        if direction == "SELL" and candles[i]["close"] < min(x["low"] for x in prior):
            return i
    return None


def find_fvg(candles, direction, start_index, end_index):
    for i in range(end_index, max(start_index + 1, 1), -1):
        if i < 2:
            continue
        first, third = candles[i - 2], candles[i]
        if direction == "BUY" and third["low"] > first["high"]:
            return {
                "low": first["high"], "high": third["low"],
                "time": third["time"], "kind": "FVG",
            }
        if direction == "SELL" and third["high"] < first["low"]:
            return {
                "low": third["high"], "high": first["low"],
                "time": third["time"], "kind": "FVG",
            }
    return None


def find_order_block(candles, direction, sweep_index, choch_index):
    for i in range(choch_index - 1, max(sweep_index, choch_index - 9), -1):
        candle = candles[i]
        if direction == "BUY" and candle["close"] < candle["open"]:
            if candles[choch_index]["close"] > candle["high"]:
                return {
                    "low": candle["low"], "high": candle["open"],
                    "time": candle["time"], "kind": "Order Block",
                }
        if direction == "SELL" and candle["close"] > candle["open"]:
            if candles[choch_index]["close"] < candle["low"]:
                return {
                    "low": candle["open"], "high": candle["high"],
                    "time": candle["time"], "kind": "Order Block",
                }
    return None


def find_entry_zone(candles, direction, sweep_index, choch_index):
    ob = find_order_block(candles, direction, sweep_index, choch_index)
    fvg = find_fvg(candles, direction, sweep_index + 1, choch_index)
    choices = [z for z in (ob, fvg) if z and z["low"] < z["high"]]
    return max(choices, key=lambda z: z["time"]) if choices else None


def detect_ict_setup(candles_5m, candles_1h, direction):
    if len(candles_1h) < 10 or len(candles_5m) < 40:
        return None, "Not enough completed 1H/5M candles."

    levels = find_1h_levels(candles_1h, direction)
    if not levels:
        wanted = "Support" if direction == "BUY" else "Resistance"
        return None, f"No nearby confirmed 1H {wanted} level."

    sweep_index, swept_level, sr = find_liquidity_sweep(
        candles_5m, direction, levels
    )
    if sweep_index is None:
        return None, "Waiting for 5M liquidity sweep near 1H S/R."

    choch_index = find_choch(candles_5m, direction, sweep_index)
    if choch_index is None:
        return None, "Waiting for 5M CHoCH/MSS after liquidity sweep."

    zone = find_entry_zone(candles_5m, direction, sweep_index, choch_index)
    if zone is None:
        return None, "No valid 5M Order Block or FVG after CHoCH/MSS."

    # Retest and confirmation must be two distinct completed 5M candles.
    retest_index = None
    for i in range(choch_index + 1, len(candles_5m) - 1):
        candle = candles_5m[i]
        if candle["time"] <= zone["time"]:
            continue
        touched = candle["low"] <= zone["high"] and candle["high"] >= zone["low"]
        if touched:
            retest_index = i

    if retest_index is None or retest_index != len(candles_5m) - 2:
        return None, "Waiting for OB/FVG retest, then separate confirmation candle."

    retest = candles_5m[retest_index]
    confirmation = candles_5m[-1]

    if direction == "BUY":
        confirmed = (
            confirmation["close"] > confirmation["open"]
            and confirmation["close"] > zone["high"]
            and confirmation["close"] > retest["high"]
        )
    else:
        confirmed = (
            confirmation["close"] < confirmation["open"]
            and confirmation["close"] < zone["low"]
            and confirmation["close"] < retest["low"]
        )

    if not confirmed:
        return None, "Retest seen; waiting for completed 5M confirmation candle."

    entry = confirmation["close"]
    recent = candles_5m[-5:]
    buffer = entry * SL_BUFFER_PERCENT / 100

    if direction == "BUY":
        stop_loss = min(
            zone["low"], min(x["low"] for x in recent), swept_level
        ) - buffer
        risk_distance = entry - stop_loss
        take_profit = entry + risk_distance * REWARD_RISK
    else:
        stop_loss = max(
            zone["high"], max(x["high"] for x in recent), swept_level
        ) + buffer
        risk_distance = stop_loss - entry
        take_profit = entry - risk_distance * REWARD_RISK

    if risk_distance <= 0 or take_profit <= 0:
        return None, "Invalid risk calculation."

    return {
        "direction": direction,
        "entry": entry,
        "stop_loss": stop_loss,
        "take_profit": take_profit,
        "zone_low": zone["low"],
        "zone_high": zone["high"],
        "zone_type": zone["kind"],
        "sr_type": sr["type"],
        "sr_level": sr["level"],
        "swept_level": swept_level,
        "signal_time": confirmation["time"].isoformat(),
        "signal_key": (
            f"{confirmation['time'].isoformat()}|{direction}|"
            f"{zone['kind']}|{zone['low']:.6f}|{zone['high']:.6f}"
        ),
    }, ""


# ------------------------- HIGH-IMPACT NEWS FILTER ----------

def get_high_impact_events():
    now = datetime.now(UTC)
    checked = NEWS_CACHE["checked"]
    if checked and NEWS_CACHE["events"] is not None:
        if now - checked < timedelta(minutes=30):
            return NEWS_CACHE["events"]

    response = requests.get(
        NEWS_URL, headers={"User-Agent": "Mozilla/5.0"}, timeout=15
    )
    response.raise_for_status()
    events = response.json()
    if not isinstance(events, list) or not events:
        raise ValueError("Economic calendar is empty or invalid.")
    NEWS_CACHE["checked"] = now
    NEWS_CACHE["events"] = events
    return events


def is_news_blocked(pair):
    # JPY remains excluded as previously configured.
    currencies = {
        "EUR/USD": {"EUR", "USD"},
        "GBP/JPY": {"GBP"},
    }.get(pair, set())

    try:
        events = get_high_impact_events()
    except Exception as exc:
        logger.warning("Calendar unavailable; blocking signals: %s", exc)
        return True, "Economic calendar unavailable"

    now = datetime.now(UTC)
    for event in events:
        try:
            if str(event.get("impact", "")).lower() != "high":
                continue
            if str(event.get("country", "")).upper() not in currencies:
                continue
            date_text = event.get("date")
            if not date_text:
                continue
            event_time = datetime.fromisoformat(
                str(date_text).replace("Z", "+00:00")
            )
            if event_time.tzinfo is None:
                event_time = event_time.replace(tzinfo=UTC)
            else:
                event_time = event_time.astimezone(UTC)
            if abs((event_time - now).total_seconds()) <= 15 * 60:
                return True, f"High impact news: {event.get('title', 'High impact news')}"
        except (TypeError, ValueError):
            continue
    return False, ""


# ------------------------- SIGNAL ENGINE --------------------

def get_signal(pair, yahoo_symbol):
    candles_5m = get_candles(yahoo_symbol, "5m")
    candles_1h = get_candles(yahoo_symbol, "60m")

    buy, buy_reason = detect_ict_setup(candles_5m, candles_1h, "BUY")
    sell, sell_reason = detect_ict_setup(candles_5m, candles_1h, "SELL")

    if buy and sell:
        return None, "Conflicting BUY and SELL ICT conditions."
    if not buy and not sell:
        return None, f"BUY: {buy_reason} | SELL: {sell_reason}"

    result = buy or sell
    result["pair"] = pair
    return result, ""


# ------------------------- TRADE JOURNAL --------------------

def load_trades():
    try:
        with open(TRADES_FILE, "r", encoding="utf-8") as f:
            data = json.load(f)
        return data if isinstance(data, list) else []
    except (FileNotFoundError, json.JSONDecodeError, OSError):
        return []


def save_trades(trades):
    temp = TRADES_FILE + ".tmp"
    with open(temp, "w", encoding="utf-8") as f:
        json.dump(trades, f, indent=2)
    os.replace(temp, TRADES_FILE)


def record_signal(signal):
    trades = load_trades()
    trades.append({
        **signal,
        "status": "OPEN",
        "result_r": None,
        "created_at": datetime.now(UTC).isoformat(),
    })
    save_trades(trades)


def update_trade_results():
    """
    Check every OPEN signal against completed Yahoo 5M candles.
    Return only trades newly changed to WIN/LOSS so Telegram can notify
    each result once. If both SL and TP are inside one candle, count LOSS
    conservatively because candle data does not reveal which was hit first.
    """
    trades = load_trades()
    newly_closed = []
    changed = False

    for trade in trades:
        if trade.get("status") != "OPEN":
            continue

        symbol = SYMBOLS.get(trade.get("pair"))
        if not symbol:
            continue

        try:
            candles = get_candles(symbol, "5m")
            entry_time = datetime.fromisoformat(trade["signal_time"])
            if entry_time.tzinfo is None:
                entry_time = entry_time.replace(tzinfo=UTC)

            later = [c for c in candles if c["time"] > entry_time]
            direction = trade["direction"]
            sl = float(trade["stop_loss"])
            tp = float(trade["take_profit"])

            for candle in later:
                if direction == "BUY":
                    hit_sl = candle["low"] <= sl
                    hit_tp = candle["high"] >= tp
                else:
                    hit_sl = candle["high"] >= sl
                    hit_tp = candle["low"] <= tp

                # Conservative handling if both are hit in one 5M candle.
                if hit_sl:
                    trade.update(
                        status="LOSS",
                        result_r=-1,
                        closed_at=candle["time"].isoformat(),
                        close_reason="Stop Loss hit",
                        close_price=sl,
                    )
                    newly_closed.append(dict(trade))
                    changed = True
                    break

                if hit_tp:
                    trade.update(
                        status="WIN",
                        result_r=REWARD_RISK,
                        closed_at=candle["time"].isoformat(),
                        close_reason="Take Profit hit",
                        close_price=tp,
                    )
                    newly_closed.append(dict(trade))
                    changed = True
                    break

        except Exception as exc:
            logger.warning(
                "Could not update trade %s: %s",
                trade.get("pair"),
                exc,
            )

    if changed:
        save_trades(trades)

    return newly_closed


def make_daily_report():
    today = datetime.now(QATAR).date()
    todays = []
    for trade in load_trades():
        try:
            created = datetime.fromisoformat(trade["created_at"])
            if created.tzinfo is None:
                created = created.replace(tzinfo=UTC)
            if created.astimezone(QATAR).date() == today:
                todays.append(trade)
        except (KeyError, TypeError, ValueError):
            continue

    wins = sum(x.get("status") == "WIN" for x in todays)
    losses = sum(x.get("status") == "LOSS" for x in todays)
    opened = sum(x.get("status") == "OPEN" for x in todays)
    net_r = sum(float(x.get("result_r") or 0) for x in todays)
    return (
        f"📊 Daily report — {today.isoformat()} (Qatar)\n\n"
        f"Trades: {len(todays)}\nWins: {wins}\nLosses: {losses}\n"
        f"Open: {opened}\nNet result: {net_r:+.1f}R\n"
        f"Estimated result: {net_r * RISK_PERCENT:+.1f}% "
        "(paper estimate at 1% risk per trade)\n\n"
        "Journal estimate only; not verified broker P/L."
    )


# ------------------------- TELEGRAM -------------------------

def is_trading_time():
    now = datetime.now(QATAR)
    return TRADING_START_HOUR <= now.hour < TRADING_END_HOUR


def format_signal(signal):
    decimals = 3 if signal["pair"] == "GBP/JPY" else 5
    return (
        f"📈 ICT SIGNAL — {signal['pair']}\n\n"
        f"Direction: {signal['direction']}\n"
        "Strategy: 1H Support/Resistance + 5M ICT confirmation\n"
        f"1H {signal['sr_type']}: {signal['sr_level']:.{decimals}f}\n"
        f"5M liquidity sweep: {signal['swept_level']:.{decimals}f}\n"
        f"Entry zone: {signal['zone_type']}\n"
        f"Zone: {signal['zone_low']:.{decimals}f} – "
        f"{signal['zone_high']:.{decimals}f}\n\n"
        f"Entry: {signal['entry']:.{decimals}f}\n"
        f"Stop Loss: {signal['stop_loss']:.{decimals}f}\n"
        f"Take Profit: {signal['take_profit']:.{decimals}f}\n\n"
        f"Risk plan: {RISK_PERCENT:.1f}% | RR 1:{REWARD_RISK:.0f}\n"
        "5M CHoCH/MSS, OB/FVG retest and closed confirmation candle confirmed.\n"
        "Manual trading only. Check Exness price before entry.\n"
        "Yahoo Finance data may differ from Exness."
    )


def format_trade_result(trade):
    decimals = 3 if trade.get("pair") == "GBP/JPY" else 5
    is_win = trade.get("status") == "WIN"
    heading = "🟢 TRADE RESULT — WIN" if is_win else "🔴 TRADE RESULT — LOSS"
    result_r = float(trade.get("result_r") or 0)
    closed_at = trade.get("closed_at")
    try:
        closed_local = datetime.fromisoformat(closed_at).astimezone(QATAR)
        closed_text = closed_local.strftime("%Y-%m-%d %H:%M Qatar time")
    except (TypeError, ValueError):
        closed_text = "Time unavailable"

    return (
        f"{heading}\n\n"
        f"Pair: {trade.get('pair', 'Unknown')}\n"
        f"Direction: {trade.get('direction', 'Unknown')}\n"
        f"Entry: {float(trade['entry']):.{decimals}f}\n"
        f"Exit level: {float(trade.get('close_price', 0)):.{decimals}f}\n"
        f"Result: {result_r:+.1f}R "
        f"(paper estimate {result_r * RISK_PERCENT:+.1f}%)\n"
        f"Reason: {trade.get('close_reason', 'TP/SL reached')}\n"
        f"Closed: {closed_text}\n\n"
        "Journal estimate from Yahoo Finance 5M candles; "
        "not verified broker P/L. Check Exness history for actual result."
    )


async def send_closed_trade_notifications(application: Application, closed_trades):
    """Send one result message for each newly closed signal to registered chats."""
    for trade in closed_trades:
        message = format_trade_result(trade)
        for chat_id in list(CHAT_IDS):
            try:
                await application.bot.send_message(chat_id=chat_id, text=message)
            except Exception:
                logger.exception(
                    "Could not send trade result to chat %s", chat_id
                )


async def start_command(update: Update, context: ContextTypes.DEFAULT_TYPE):
    CHAT_IDS.add(update.effective_chat.id)
    await update.message.reply_text(
        "Welcome to the Forex ICT Signal Bot.\n\n"
        "Pairs: EUR/USD and GBP/JPY only\n"
        "Higher timeframe: 1H Support & Resistance\n"
        "Entry timeframe: 5M\n"
        "Setup: Liquidity sweep + CHoCH/MSS\n"
        "Entry: Order Block OR FVG retest + completed confirmation candle\n"
        "Risk plan: 1% | Risk/Reward: 1:2\n"
        "Trading hours: 02:00–23:00 Qatar time\n"
        "Daily report: 23:30 Qatar time\n\n"
        "Commands:\n"
        "/signal — check for a confirmed ICT setup\n"
        "/start — register this chat for reports\n\n"
        "Trade result notifications: WIN when TP is reached; "
        "LOSS when SL is reached.\n"
        "Signals only; the bot does not place trades."
    )


async def signal_command(update: Update, context: ContextTypes.DEFAULT_TYPE):
    chat_id = update.effective_chat.id
    CHAT_IDS.add(chat_id)
    if not is_trading_time():
        await update.message.reply_text(
            "Trading time is closed. Qatar hours: 02:00–23:00."
        )
        return

    await update.message.reply_text(
        "Checking EUR/USD and GBP/JPY 1H/5M ICT setups..."
    )
    sent = 0
    for pair, symbol in SYMBOLS.items():
        try:
            blocked, reason = is_news_blocked(pair)
            if blocked:
                logger.info("%s blocked: %s", pair, reason)
                continue
            signal, reason = await asyncio.to_thread(get_signal, pair, symbol)
            if not signal:
                logger.info("%s: %s", pair, reason)
                continue
            key = signal["signal_key"]
            if LAST_SIGNALS.get(pair) == key:
                continue
            record_signal(signal)
            LAST_SIGNALS[pair] = key
            await update.message.reply_text(format_signal(signal))
            sent += 1
        except Exception:
            logger.exception("Signal check failed for %s", pair)

    if sent == 0:
        await update.message.reply_text(
            "No confirmed ICT setup right now.\n"
            "Waiting for 1H S/R, 5M liquidity sweep, CHoCH/MSS, "
            "OB or FVG retest, and a separate completed confirmation candle."
        )


# ------------------------- BACKGROUND TASKS -----------------

async def background_tasks(application: Application):
    global LAST_REPORT_DATE

    while True:
        try:
            closed_trades = await asyncio.to_thread(update_trade_results)
            if closed_trades:
                await send_closed_trade_notifications(application, closed_trades)
        except Exception:
            logger.exception("Trade update/notification task failed.")

        if is_trading_time():
            for pair, symbol in SYMBOLS.items():
                try:
                    blocked, reason = is_news_blocked(pair)
                    if blocked:
                        logger.info("%s blocked: %s", pair, reason)
                        continue
                    signal, reason = await asyncio.to_thread(get_signal, pair, symbol)
                    if not signal:
                        logger.info("%s: %s", pair, reason)
                        continue
                    key = signal["signal_key"]
                    if LAST_SIGNALS.get(pair) == key:
                        continue
                    record_signal(signal)
                    LAST_SIGNALS[pair] = key
                    for chat_id in list(CHAT_IDS):
                        try:
                            await application.bot.send_message(
                                chat_id=chat_id,
                                text=format_signal(signal),
                            )
                        except Exception:
                            logger.exception("Could not send signal to %s", chat_id)
                except Exception:
                    logger.exception("Automatic signal check failed for %s", pair)

        now = datetime.now(QATAR)
        today = now.date()
        if (
            now.hour == DAILY_REPORT_HOUR
            and now.minute >= DAILY_REPORT_MINUTE
            and LAST_REPORT_DATE != today
        ):
            try:
                report = await asyncio.to_thread(make_daily_report)
                for chat_id in list(CHAT_IDS):
                    try:
                        await application.bot.send_message(
                            chat_id=chat_id,
                            text=report,
                        )
                    except Exception:
                        logger.exception("Could not send daily report to %s", chat_id)
                LAST_REPORT_DATE = today
            except Exception:
                logger.exception("Daily report failed.")

        await asyncio.sleep(60)


async def post_init(application: Application):
    application.create_task(background_tasks(application))


def main():
    request = HTTPXRequest(
        connect_timeout=30,
        read_timeout=30,
        write_timeout=30,
        pool_timeout=30,
    )
    application = (
        Application.builder()
        .token(TOKEN)
        .request(request)
        .post_init(post_init)
        .build()
    )
    application.add_handler(CommandHandler("start", start_command))
    application.add_handler(CommandHandler("signal", signal_command))
    logger.info("Forex ICT bot is starting.")
    application.run_polling(
        allowed_updates=Update.ALL_TYPES,
        drop_pending_updates=True,
    )


if __name__ == "__main__":
    main()
