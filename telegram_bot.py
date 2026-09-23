"""
Telegram front-end for the BTC scanner in main.py.

Walks the user through a step-by-step conversation to collect a time
window + target amount, then calls main.find_matches(...) and reports
back whatever it found. All the actual blockchain-searching logic lives
in main.py — this file is just the chat UI on top of it.

Requires: pip install pyTelegramBotAPI
"""

import os
import re
import sqlite3
import threading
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

# Telegram @usernames (no "@", comma-separated) that skip the daily search
# limit entirely — set ADMIN_USERNAMES in .env, e.g. ADMIN_USERNAMES=rodi123
ADMIN_USERNAMES = {
    u.strip().lower().lstrip("@")
    for u in os.environ.get("ADMIN_USERNAMES", "").split(",")
    if u.strip()
}

DAILY_SEARCH_LIMIT = 10  # per non-admin user, resets at UTC midnight

INTRO = (
    "🔎 *BTC Transaction Finder*\n"
    "I search the Bitcoin blockchain for a transaction by amount and rough time — "
    "across full history, not just recent blocks.\n\n"
    "Let's find yours 👇"
)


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


def is_admin(user):
    return (user.username or "").lower() in ADMIN_USERNAMES


# =====================================================================
# Daily per-user search limit, backed by a tiny SQLite table so it
# survives a restart/redeploy instead of resetting to zero every time.
# Keyed by Telegram user id (not username — ids are stable, usernames can
# change or be unset). Admins (ADMIN_USERNAMES) bypass this entirely.
# =====================================================================
USAGE_DB_PATH = "usage.sqlite3"
_usage_db_lock = threading.Lock()  # sqlite3 connections aren't thread-safe; serialize access


def _usage_conn():
    conn = sqlite3.connect(USAGE_DB_PATH)
    conn.execute(
        "CREATE TABLE IF NOT EXISTS usage ("
        "user_id INTEGER NOT NULL, date TEXT NOT NULL, count INTEGER NOT NULL DEFAULT 0, "
        "PRIMARY KEY (user_id, date))"
    )
    return conn


def _today():
    return datetime.now(timezone.utc).strftime("%Y-%m-%d")


def searches_used_today(user_id):
    with _usage_db_lock:
        conn = _usage_conn()
        try:
            row = conn.execute(
                "SELECT count FROM usage WHERE user_id = ? AND date = ?", (user_id, _today())
            ).fetchone()
            return row[0] if row else 0
        finally:
            conn.close()


def record_search_used(user_id):
    with _usage_db_lock:
        conn = _usage_conn()
        try:
            conn.execute(
                "INSERT INTO usage (user_id, date, count) VALUES (?, ?, 1) "
                "ON CONFLICT(user_id, date) DO UPDATE SET count = count + 1",
                (user_id, _today()),
            )
            conn.commit()
        finally:
            conn.close()


# =====================================================================
# Tracks the in-flight BigQuery job per chat (so /stop can cancel a
# running search) and which chats a user deliberately /stop-ped (so the
# search's own error handler doesn't also send a confusing "something
# went wrong" message right after).
# =====================================================================
_active_jobs = {}
_active_jobs_lock = threading.Lock()
_stopped_chats = set()
_stopped_chats_lock = threading.Lock()


# =====================================================================
# Step-by-step conversation, chained via telebot's register_next_step_handler
# (each step passes what it has collected so far as extra args to the next).
# =====================================================================
def begin_scan(message):
    user = message.from_user
    if not is_admin(user) and searches_used_today(user.id) >= DAILY_SEARCH_LIMIT:
        bot.send_message(
            message.chat.id,
            f"🚦 You've used all {DAILY_SEARCH_LIMIT} of today's searches. Try again after midnight UTC.",
        )
        return
    ask_start_time(message.chat.id)


@bot.message_handler(commands=["start"])
def cmd_start(message):
    bot.send_message(message.chat.id, INTRO, parse_mode="Markdown")
    begin_scan(message)


@bot.message_handler(commands=["scan"])
def cmd_scan(message):
    begin_scan(message)


def is_stop_command(text):
    # pyTelegramBotAPI routes a chat's next message straight to whatever
    # register_next_step_handler callback is waiting, *before* it ever
    # reaches @bot.message_handler(commands=[...]) — so /stop typed
    # mid-conversation would otherwise land in e.g. step_tolerance and get
    # rejected as "not a number" instead of stopping anything. Every step_*
    # function below checks this first and calls handle_stop() itself.
    if not text:
        return False
    command = text.strip().split()[0].lower().split("@")[0]  # strip a "@botname" suffix if present
    return command in ("/stop", "/cancel")


def handle_stop(message):
    chat_id = message.chat.id
    bot.clear_step_handler(message)

    with _active_jobs_lock:
        job = _active_jobs.get(chat_id)

    if job is not None:
        with _stopped_chats_lock:
            _stopped_chats.add(chat_id)
        try:
            job.cancel()
        except Exception:
            pass  # best-effort — we've already told the user it's stopped either way
        bot.send_message(chat_id, "🛑 Stopped. Send /scan to search again.")
    else:
        bot.send_message(chat_id, "❎ Cancelled. Send /scan whenever you're ready to try again.")


@bot.message_handler(commands=["stop", "cancel"])
def cmd_stop(message):
    handle_stop(message)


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
    if is_stop_command(message.text):
        handle_stop(message)
        return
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
    if is_stop_command(message.text):
        handle_stop(message)
        return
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
    if is_stop_command(message.text):
        handle_stop(message)
        return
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
    if is_stop_command(message.text):
        handle_stop(message)
        return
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
    if is_stop_command(message.text):
        handle_stop(message)
        return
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
    if is_stop_command(message.text):
        handle_stop(message)
        return
    try:
        tolerance_btc = parse_btc_amount(message.text, allow_zero=True)
    except ValueError as e:
        msg = bot.send_message(message.chat.id, str(e), parse_mode="Markdown")
        bot.register_next_step_handler(msg, step_tolerance, start_str, end_str, tz_name, know_timezone, amount_btc)
        return

    run_search(message, start_str, end_str, tz_name, know_timezone, amount_btc, tolerance_btc)


# =====================================================================
# Runs the actual search once all inputs are collected, and reports back.
# =====================================================================
def run_search(message, start_str, end_str, tz_name, know_timezone, amount_btc, tolerance_btc):
    chat_id = message.chat.id
    user = message.from_user

    bot.send_message(chat_id, "🔍 Searching the blockchain... this can take a moment. Send /stop to cancel.")

    # Counts as a used search the moment it's launched, win or lose — this
    # is what actually costs a BigQuery query, so retries and /stop-ped
    # searches still count, otherwise the limit could be trivially dodged.
    if not is_admin(user):
        record_search_used(user.id)

    def register_job(job):
        with _active_jobs_lock:
            _active_jobs[chat_id] = job

    try:
        start_ts = resolve_start_ts(start_str, tz_name, know_timezone)
        end_ts = resolve_end_ts(end_str, tz_name, know_timezone)
        matches = find_matches(start_ts, end_ts, amount_btc, tolerance_btc, on_job_started=register_job)
    except SearchWindowTooLargeError:
        bot.send_message(chat_id, "📏 That time window is too wide to search. Try a narrower range, then /scan again.")
        return
    except Exception:
        with _stopped_chats_lock:
            was_stopped = chat_id in _stopped_chats
            _stopped_chats.discard(chat_id)
        if not was_stopped:
            traceback.print_exc()
            bot.send_message(chat_id, "⚠️ Something went wrong while searching. Send /scan to try again.")
        return
    finally:
        with _active_jobs_lock:
            _active_jobs.pop(chat_id, None)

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
        lines.append(
            f"💰 *{m['value_btc']} BTC*\n"
            f"📍 `{m['address']}`\n"
            f"🧾 `{m['txid']}`\n"
            f"📦 Block {m['height']} · {block_time_str}"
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
