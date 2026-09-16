"""
Telegram front-end for the hybrid BTC scanner in main.py.

Walks the user through a step-by-step conversation to collect a time
window + target amount, then calls main.find_matches(...) and reports
back whatever it found. All the actual blockchain-searching logic lives
in main.py — this file is just the chat UI on top of it.

Requires: pip install pyTelegramBotAPI
Auth: BOT_TOKEN is read from .env (get one from @BotFather on Telegram).
"""

import os
import traceback
from datetime import datetime, timezone
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

import telebot
from dotenv import load_dotenv

from main import find_matches, resolve_start_ts, resolve_end_ts

load_dotenv()

BOT_TOKEN = os.environ.get("BOT_TOKEN")
if not BOT_TOKEN:
    raise RuntimeError("Set BOT_TOKEN in .env (get one from @BotFather on Telegram)")

# threaded=True (the default) runs each chat's handlers on a worker thread,
# so one user's slow find_matches() call (BigQuery job + REST pagination)
# doesn't freeze the bot for everyone else.
bot = telebot.TeleBot(BOT_TOKEN, threaded=True, num_threads=4)

DATETIME_FORMAT = "%Y-%m-%d %H:%M:%S"
MAX_RESULTS_SHOWN = 3  # cap on matches sent back per search, see send_results()


# =====================================================================
# Small validators — each raises ValueError with a user-facing message
# on bad input, so the step functions below can just try/except them.
# =====================================================================
def parse_datetime_str(text):
    text = text.strip()
    try:
        datetime.strptime(text, DATETIME_FORMAT)
    except ValueError:
        raise ValueError(f"That doesn't look like {DATETIME_FORMAT} (e.g. 2026-01-11 09:40:00). Try again:")
    return text


def parse_yes_no(text):
    text = text.strip().lower()
    if text in ("yes", "y"):
        return True
    if text in ("no", "n"):
        return False
    raise ValueError("Please answer yes or no:")


def parse_timezone_name(text):
    text = text.strip()
    try:
        ZoneInfo(text)
    except ZoneInfoNotFoundError:
        raise ValueError(f'"{text}" isn\'t a recognized timezone name (e.g. UTC, CET, EST). Try again:')
    return text


def parse_btc_amount(text):
    text = text.strip()
    try:
        value = float(text)
    except ValueError:
        raise ValueError("That's not a number. Send a BTC amount (e.g. 0.5):")
    if value <= 0:
        raise ValueError("Amount must be positive. Try again:")
    return value


# =====================================================================
# Step-by-step conversation, chained via telebot's register_next_step_handler
# (each step passes what it has collected so far as extra args to the next).
# =====================================================================
@bot.message_handler(commands=["start", "scan"])
def cmd_scan(message):
    msg = bot.send_message(
        message.chat.id,
        f"Let's search for a transaction. Send the *start* date & time ({DATETIME_FORMAT}):",
        parse_mode="Markdown",
    )
    bot.register_next_step_handler(msg, step_start_time)


@bot.message_handler(commands=["cancel"])
def cmd_cancel(message):
    bot.clear_step_handler(message)
    bot.send_message(message.chat.id, "Cancelled. Send /scan to start over.")


def step_start_time(message):
    try:
        start_str = parse_datetime_str(message.text)
    except ValueError as e:
        msg = bot.send_message(message.chat.id, str(e))
        bot.register_next_step_handler(msg, step_start_time)
        return

    msg = bot.send_message(message.chat.id, f"Send the *end* date & time ({DATETIME_FORMAT}):", parse_mode="Markdown")
    bot.register_next_step_handler(msg, step_end_time, start_str)


def step_end_time(message, start_str):
    try:
        end_str = parse_datetime_str(message.text)
    except ValueError as e:
        msg = bot.send_message(message.chat.id, str(e))
        bot.register_next_step_handler(msg, step_end_time, start_str)
        return

    msg = bot.send_message(message.chat.id, "Do you know the exact timezone those times are in? (yes/no)")
    bot.register_next_step_handler(msg, step_know_timezone, start_str, end_str)


def step_know_timezone(message, start_str, end_str):
    try:
        know_timezone = parse_yes_no(message.text)
    except ValueError as e:
        msg = bot.send_message(message.chat.id, str(e))
        bot.register_next_step_handler(msg, step_know_timezone, start_str, end_str)
        return

    if know_timezone:
        msg = bot.send_message(message.chat.id, "Send the timezone name (e.g. UTC, CET, EST):")
        bot.register_next_step_handler(msg, step_timezone_name, start_str, end_str)
    else:
        msg = bot.send_message(
            message.chat.id,
            "OK, widening the window to cover every possible timezone. Send the target amount in BTC (e.g. 0.5):",
        )
        bot.register_next_step_handler(msg, step_amount, start_str, end_str, "UTC", False)


def step_timezone_name(message, start_str, end_str):
    try:
        tz_name = parse_timezone_name(message.text)
    except ValueError as e:
        msg = bot.send_message(message.chat.id, str(e))
        bot.register_next_step_handler(msg, step_timezone_name, start_str, end_str)
        return

    msg = bot.send_message(message.chat.id, "Send the target amount in BTC (e.g. 0.5):")
    bot.register_next_step_handler(msg, step_amount, start_str, end_str, tz_name, True)


def step_amount(message, start_str, end_str, tz_name, know_timezone):
    try:
        amount_btc = parse_btc_amount(message.text)
    except ValueError as e:
        msg = bot.send_message(message.chat.id, str(e))
        bot.register_next_step_handler(msg, step_amount, start_str, end_str, tz_name, know_timezone)
        return

    msg = bot.send_message(message.chat.id, "Send the tolerance in BTC (e.g. 0.0001, +/- around the target amount):")
    bot.register_next_step_handler(msg, step_tolerance, start_str, end_str, tz_name, know_timezone, amount_btc)


def step_tolerance(message, start_str, end_str, tz_name, know_timezone, amount_btc):
    try:
        tolerance_btc = parse_btc_amount(message.text)
    except ValueError as e:
        msg = bot.send_message(message.chat.id, str(e))
        bot.register_next_step_handler(msg, step_tolerance, start_str, end_str, tz_name, know_timezone, amount_btc)
        return

    run_search(message.chat.id, start_str, end_str, tz_name, know_timezone, amount_btc, tolerance_btc)


# =====================================================================
# Runs the actual search once all inputs are collected, and reports back.
# =====================================================================
def run_search(chat_id, start_str, end_str, tz_name, know_timezone, amount_btc, tolerance_btc):
    bot.send_message(chat_id, "🔍 Searching... this can take a little while, hang on.")

    try:
        start_ts = resolve_start_ts(start_str, tz_name, know_timezone)
        end_ts = resolve_end_ts(end_str, tz_name, know_timezone)
        matches = find_matches(start_ts, end_ts, amount_btc, tolerance_btc)
    except Exception:
        traceback.print_exc()
        bot.send_message(chat_id, "Something went wrong while searching. Check the bot's logs, or /scan to try again.")
        return

    send_results(chat_id, matches)


def send_results(chat_id, matches):
    if not matches:
        bot.send_message(chat_id, "No matches found in that window. Send /scan to try again.")
        return

    # A wide/unbounded window can turn up way more matches than anyone
    # wants to read — and formatting+sending each one is a Telegram API
    # call, so a huge result set risks tripping Telegram's own rate limit
    # (429) on top of being spammy. Cap what we show and tell the user
    # there's more, rather than sending everything.
    total = len(matches)
    shown = matches[:MAX_RESULTS_SHOWN]

    lines = []
    for m in shown:
        block_time_str = datetime.fromtimestamp(m["block_time"], tz=timezone.utc).strftime("%Y-%m-%d %H:%M:%S UTC")
        lines.append(
            f"*{m['value_btc']} BTC* -> `{m['address']}`\n"
            f"txid: `{m['txid']}`\n"
            f"block {m['height']} ({block_time_str}) [{m['source']}]"
        )

    # MAX_RESULTS_SHOWN keeps this well under Telegram's 4096-char limit,
    # so one message is always enough — no chunking needed.
    bot.send_message(chat_id, "\n\n".join(lines), parse_mode="Markdown")

    if total > MAX_RESULTS_SHOWN:
        bot.send_message(
            chat_id,
            f"Showing {MAX_RESULTS_SHOWN} of {total} matches. Narrow the time window, amount, or "
            f"tolerance and /scan again to see others.",
        )
    else:
        bot.send_message(chat_id, f"Done — {total} match(es). Send /scan to search again.")


if __name__ == "__main__":
    print("Bot starting...")
    bot.infinity_polling()
