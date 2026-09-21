"""
Telegram front-end for the hybrid BTC scanner in main.py.

Walks the user through a step-by-step conversation to collect a time
window + target amount, then calls main.find_matches(...) and reports
back whatever it found. All the actual blockchain-searching logic lives
in main.py — this file is just the chat UI on top of it.

Requires: pip install pyTelegramBotAPI
"""

import os
import re
import traceback
import unicodedata
from datetime import datetime, timezone
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

import telebot
from dotenv import load_dotenv

from main import SearchWindowTooLargeError, find_matches, resolve_start_ts, resolve_end_ts

load_dotenv()

BOT_TOKEN = os.environ.get("BOT_TOKEN")
if not BOT_TOKEN:
    raise RuntimeError("Set BOT_TOKEN in .env (get one from @BotFather on Telegram)")

bot = telebot.TeleBot(BOT_TOKEN, threaded=True, num_threads=4)

DATETIME_FORMAT = "%Y-%m-%d %H:%M:%S"
MAX_RESULTS_SHOWN = 3  # cap on matches sent back per search, see send_results()

# Friendlier labels for the internal "bigquery" / "rest" source tags on
# each match — same info, phrased for a reader who isn't looking at the code.
SOURCE_LABELS = {
    "bigquery": "historical archive",
    "rest": "live chain",
}

INTRO = (
    "🔎 *BTC Transaction Finder*\n"
    "I search the Bitcoin blockchain for a transaction by amount and rough time — "
    "across full history, not just recent blocks.\n\n"
    "Let's find yours 👇"
)


# =====================================================================
# Small validators — each raises ValueError with a user-facing message
# on bad input, so the step functions below can just try/except them.
# =====================================================================

# Copy-pasting from a web page (e.g. mempool.space) often carries Unicode
# lookalikes that strptime()/float() choke on even though they look
# identical to a human: non-breaking/narrow spaces instead of a plain
# space, en-dashes or minus signs instead of a hyphen, invisible
# zero-width joiners, etc. Normalize all of that away before validating.
_DASH_LOOKALIKES = "‐‑‒–—―−⸺⸻﹘﹣－"


def normalize_input(text):
    text = unicodedata.normalize("NFKC", text)
    text = "".join(" " if unicodedata.category(ch) == "Zs" else ch for ch in text)  # any unicode space -> " "
    text = "".join(ch for ch in text if unicodedata.category(ch) != "Cf")  # drop invisible format chars
    text = "".join("-" if ch in _DASH_LOOKALIKES else ch for ch in text)  # any dash/minus lookalike -> "-"
    return re.sub(r"\s+", " ", text).strip()


def parse_datetime_str(text):
    text = normalize_input(text)
    try:
        datetime.strptime(text, DATETIME_FORMAT)
    except ValueError:
        raise ValueError(f"Hmm, that doesn't match `{DATETIME_FORMAT}`.\nExample: `2026-01-11 09:40:00` — try again:")
    return text


def parse_yes_no(text):
    text = normalize_input(text).lower()
    if text in ("yes", "y"):
        return True
    if text in ("no", "n"):
        return False
    raise ValueError("Just reply `yes` or `no`:")


def parse_timezone_name(text):
    text = normalize_input(text)
    try:
        ZoneInfo(text)
    except ZoneInfoNotFoundError:
        raise ValueError(f"I don't recognize the timezone `{text}`.\nTry something like `UTC`, `CET`, or `EST`:")
    return text


def parse_btc_amount(text, allow_zero=False):
    # BTC amounts never legitimately contain spaces, but mempool.space
    # displays them digit-grouped (e.g. "0.001 234 5") — strip whitespace
    # entirely here rather than just collapsing it.
    text = normalize_input(text).replace(" ", "")
    try:
        value = float(text)
    except ValueError:
        raise ValueError("That's not a number. Send a BTC amount, e.g. `0.5`:")
    if value < 0 or (value == 0 and not allow_zero):
        raise ValueError("Amount has to be greater than 0. Try again:")
    return value


# =====================================================================
# Step-by-step conversation, chained via telebot's register_next_step_handler
# (each step passes what it has collected so far as extra args to the next).
# =====================================================================
@bot.message_handler(commands=["start"])
def cmd_start(message):
    bot.send_message(message.chat.id, INTRO, parse_mode="Markdown")
    ask_start_time(message.chat.id)


@bot.message_handler(commands=["scan"])
def cmd_scan(message):
    ask_start_time(message.chat.id)


@bot.message_handler(commands=["cancel"])
def cmd_cancel(message):
    bot.clear_step_handler(message)
    bot.send_message(message.chat.id, "❎ Cancelled. Send /scan whenever you're ready to try again.")


def ask_start_time(chat_id):
    msg = bot.send_message(
        chat_id,
        f"*Step 1/5 — Start time* 🕐\n"
        f"Earliest the transaction could have happened.\n\n"
        f"Format: `{DATETIME_FORMAT}`\n"
        f"Example: `2026-01-11 09:40:00`",
        parse_mode="Markdown",
    )
    bot.register_next_step_handler(msg, step_start_time)


def step_start_time(message):
    try:
        start_str = parse_datetime_str(message.text)
    except ValueError as e:
        msg = bot.send_message(message.chat.id, str(e), parse_mode="Markdown")
        bot.register_next_step_handler(msg, step_start_time)
        return

    msg = bot.send_message(
        message.chat.id,
        f"*Step 2/5 — End time* 🕐\nLatest it could have happened.\n\nFormat: `{DATETIME_FORMAT}`",
        parse_mode="Markdown",
    )
    bot.register_next_step_handler(msg, step_end_time, start_str)


def step_end_time(message, start_str):
    try:
        end_str = parse_datetime_str(message.text)
    except ValueError as e:
        msg = bot.send_message(message.chat.id, str(e), parse_mode="Markdown")
        bot.register_next_step_handler(msg, step_end_time, start_str)
        return

    msg = bot.send_message(
        message.chat.id,
        "*Step 3/5 — Timezone* 🌍\nDo you know exactly what timezone those times are in?\n\n"
        "Reply `yes` or `no` — not sure? Say `no` and I'll widen the search to cover every timezone.",
        parse_mode="Markdown",
    )
    bot.register_next_step_handler(msg, step_know_timezone, start_str, end_str)


def step_know_timezone(message, start_str, end_str):
    try:
        know_timezone = parse_yes_no(message.text)
    except ValueError as e:
        msg = bot.send_message(message.chat.id, str(e), parse_mode="Markdown")
        bot.register_next_step_handler(msg, step_know_timezone, start_str, end_str)
        return

    if know_timezone:
        msg = bot.send_message(message.chat.id, "Which timezone? e.g. `UTC`, `CET`, `EST`", parse_mode="Markdown")
        bot.register_next_step_handler(msg, step_timezone_name, start_str, end_str)
    else:
        msg = bot.send_message(
            message.chat.id,
            "Got it — widening the search to be safe.\n\n"
            "*Step 4/5 — Amount* 💰\nWhat BTC amount are you looking for?\n\nExample: `0.5`",
            parse_mode="Markdown",
        )
        bot.register_next_step_handler(msg, step_amount, start_str, end_str, "UTC", False)


def step_timezone_name(message, start_str, end_str):
    try:
        tz_name = parse_timezone_name(message.text)
    except ValueError as e:
        msg = bot.send_message(message.chat.id, str(e), parse_mode="Markdown")
        bot.register_next_step_handler(msg, step_timezone_name, start_str, end_str)
        return

    msg = bot.send_message(
        message.chat.id,
        "*Step 4/5 — Amount* 💰\nWhat BTC amount are you looking for?\n\nExample: `0.5`",
        parse_mode="Markdown",
    )
    bot.register_next_step_handler(msg, step_amount, start_str, end_str, tz_name, True)


def step_amount(message, start_str, end_str, tz_name, know_timezone):
    try:
        amount_btc = parse_btc_amount(message.text)
    except ValueError as e:
        msg = bot.send_message(message.chat.id, str(e), parse_mode="Markdown")
        bot.register_next_step_handler(msg, step_amount, start_str, end_str, tz_name, know_timezone)
        return

    msg = bot.send_message(
        message.chat.id,
        "*Step 5/5 — Tolerance* 🎯\nHow much wiggle room around that amount?\n\n"
        "Example: `0.0001` (± 0.0001 BTC), or send `0` for an exact match.",
        parse_mode="Markdown",
    )
    bot.register_next_step_handler(msg, step_tolerance, start_str, end_str, tz_name, know_timezone, amount_btc)


def step_tolerance(message, start_str, end_str, tz_name, know_timezone, amount_btc):
    try:
        tolerance_btc = parse_btc_amount(message.text, allow_zero=True)
    except ValueError as e:
        msg = bot.send_message(message.chat.id, str(e), parse_mode="Markdown")
        bot.register_next_step_handler(msg, step_tolerance, start_str, end_str, tz_name, know_timezone, amount_btc)
        return

    run_search(message.chat.id, start_str, end_str, tz_name, know_timezone, amount_btc, tolerance_btc)


# =====================================================================
# Runs the actual search once all inputs are collected, and reports back.
# =====================================================================
def run_search(chat_id, start_str, end_str, tz_name, know_timezone, amount_btc, tolerance_btc):
    bot.send_message(chat_id, "🔍 Searching the blockchain... this can take a moment.")

    try:
        start_ts = resolve_start_ts(start_str, tz_name, know_timezone)
        end_ts = resolve_end_ts(end_str, tz_name, know_timezone)
        matches = find_matches(start_ts, end_ts, amount_btc, tolerance_btc)
    except SearchWindowTooLargeError:
        bot.send_message(chat_id, "📏 That time window is too wide to search. Try a narrower range, then /scan again.")
        return
    except Exception:
        traceback.print_exc()
        bot.send_message(chat_id, "⚠️ Something went wrong while searching. Send /scan to try again.")
        return

    send_results(chat_id, matches)


def send_results(chat_id, matches):
    if not matches:
        bot.send_message(
            chat_id,
            "❌ No matches found in that window.\nTry a wider time range or tolerance, then /scan again.",
        )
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
        block_time_str = datetime.fromtimestamp(m["block_time"], tz=timezone.utc).strftime("%Y-%m-%d %H:%M UTC")
        source_label = SOURCE_LABELS.get(m["source"], m["source"])
        lines.append(
            f"💰 *{m['value_btc']} BTC*\n"
            f"📍 `{m['address']}`\n"
            f"🧾 `{m['txid']}`\n"
            f"📦 Block {m['height']} · {block_time_str} · {source_label}"
        )

    # MAX_RESULTS_SHOWN keeps this well under Telegram's 4096-char limit,
    # so one message is always enough — no chunking needed.
    bot.send_message(chat_id, "\n\n".join(lines), parse_mode="Markdown")

    if total > MAX_RESULTS_SHOWN:
        bot.send_message(
            chat_id,
            f"Showing {MAX_RESULTS_SHOWN} of {total} matches. Narrow the time window, amount, or "
            f"tolerance and /scan again to see the rest.",
        )
    else:
        bot.send_message(chat_id, f"✅ Found {total} match{'es' if total != 1 else ''}. Send /scan to search again.")


if __name__ == "__main__":
    print("Bot starting...")
    bot.infinity_polling()
