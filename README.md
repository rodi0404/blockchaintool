# BTC Transaction Finder

Find a Bitcoin transaction from a rough amount and a rough time, through a Telegram bot.

![Python](https://img.shields.io/badge/Python-3.12-3776AB?logo=python&logoColor=white)
![Google BigQuery](https://img.shields.io/badge/Google%20BigQuery-669DF6?logo=googlebigquery&logoColor=white)
![SQLite](https://img.shields.io/badge/SQLite-003B57?logo=sqlite&logoColor=white)
![Telegram](https://img.shields.io/badge/Telegram%20Bot-26A5E4?logo=telegram&logoColor=white)
![Docker](https://img.shields.io/badge/Docker-2496ED?logo=docker&logoColor=white)

## Overview

You often know roughly how much BTC was sent and roughly when, but not the transaction ID. Block explorers can look up a transaction or an address, but they can't search the chain by amount.

This project does. You give it a time window, an amount and a tolerance, and it searches every transaction output in that window across the full history of the Bitcoin blockchain, using Google BigQuery's public `crypto_bitcoin` dataset. It returns matching outputs with their transaction ID, address, block height and block time.

The main interface is a Telegram bot that walks you through the search step by step.

## Key features

- **Full-history search on BigQuery**: queries `bigquery-public-data.crypto_bitcoin.outputs`, which is close to real time, so recent blocks are covered too.
- **Unknown-timezone widening**: if you don't know the timezone of your times, the window is widened (−6 h at the start, +7 h at the end) to cover the plausible UTC offsets.
- **Amount tolerance**: match an exact amount or anything within ± a tolerance you choose.
- **5 GB cost cap per query**: every BigQuery job sets `maximum_bytes_billed`, so a mistakenly huge window fails fast with a clear message instead of running up a bill.
- **Parameterized SQL**: user input never gets formatted into the query string.
- **Guided Telegram flow**: five steps with input validation, forgiving parsing (Unicode dashes and spaces, digit-grouped amounts) and cancel at any point, including a search already running.
- **Daily usage limit in SQLite**: 10 searches per user per day (resets at UTC midnight), stored in SQLite so it survives restarts. Admins listed in `ADMIN_USERNAMES` are exempt.
- **Legacy mempool.space scanner**: `btc_scanner.py` is the original standalone scanner that walks blocks through the mempool.space REST API, with exponential backoff on HTTP 429 responses.

## How it works

1. The user sends `/start` or `/scan` to the bot.
2. The bot asks for a start time, an end time, whether the timezone is known (and which one), an amount, and a tolerance.
3. The times are converted to UTC timestamps. If the timezone is unknown, the window is widened to cover the plausible UTC offsets.
4. `main.find_matches()` runs one parameterized BigQuery query over `crypto_bitcoin.outputs`, filtered by block timestamp and by value (amount ± tolerance, in satoshis), capped at 5 GB billed.
5. The bot replies with up to 3 matches (amount, address, transaction ID, block and time) and says how many more there are if the result set is larger.

## Telegram commands

| Command   | Description                                                      |
| --------- | ---------------------------------------------------------------- |
| `/start`  | Show the intro and start a new search                            |
| `/scan`   | Start a new search                                               |
| `/cancel` | Cancel the current conversation or stop a running search (alias: `/stop`) |

## How to run

### 1. Install dependencies

```bash
pip install -r requirements.txt
```

### 2. Configure `.env`

Create a `.env` file in the project root:

```env
BOT_TOKEN=your-telegram-bot-token          # from @BotFather
GOOGLE_APPLICATION_CREDENTIALS=keys/service-account.json

# Optional
ADMIN_USERNAMES=yourusername               # comma-separated, no "@"; exempt from the daily limit
```

The service account needs permission to run BigQuery jobs (the dataset itself is public). A relative credentials path is resolved against the project folder.

On a host where you can't upload a key file, set `GOOGLE_CREDENTIALS_JSON` to the full contents of the service-account JSON instead of `GOOGLE_APPLICATION_CREDENTIALS`.

### 3. Run the bot

```bash
python telegram_bot.py
```

### 4. Run a search manually (no Telegram)

Edit the variables at the top of `main.py` (`START`, `END`, or `START_BLOCK` / `END_BLOCK`, `TIMEZONE`, `KNOW_TIMEZONE`, `AMOUNT_BTC`, `TOLERANCE_BTC`), then:

```bash
python main.py
```

### 5. Run with Docker

The image runs the Telegram bot.

```bash
docker build -t btc-finder .
docker run --env-file .env -e GOOGLE_CREDENTIALS_JSON="$(cat keys/service-account.json)" btc-finder
```

`.env`, `keys/` and `*.json` are excluded from the image by `.dockerignore`, so pass credentials at runtime. `GOOGLE_CREDENTIALS_JSON` is the simplest way to do that.

## Project structure

| File               | Purpose                                                                                   |
| ------------------ | ----------------------------------------------------------------------------------------- |
| `telegram_bot.py`  | Telegram front end: guided conversation, input parsing, cancel handling, daily limit (SQLite) |
| `main.py`          | Search engine: BigQuery client, timezone widening, cost cap, `find_matches()`; also a standalone CLI |
| `btc_scanner.py`   | Legacy standalone scanner using the mempool.space REST API, with 429 backoff (needs `requests`) |
| `test.py`          | Quick check that fetches one transaction from the Blockstream API (needs `requests`)      |
| `Dockerfile`       | Python 3.12 slim image that runs `telegram_bot.py`                                        |
| `requirements.txt` | Python dependencies                                                                       |
