# Matchmaker Bot

A Telegram matchmaking bot (Russian-language UI) built with **aiogram 3** and backed by **SQLite** + **Google Sheets**.

## Features

- User registration with name, gender, and preferences collected via FSM (finite-state machine)
- Questionnaire-based matching: users answer a set of questions synced from Google Sheets
- Pairwise match scoring based on compatible answers
- Admin controls: sync questions, reset users, manage admins
- The background worker mirrors profiles, answers, and match results to Google Sheets

## Prerequisites

- Python 3.10+
- A [Telegram bot token](https://core.telegram.org/bots#botfather)
- A Google Cloud service account with the Google Sheets API enabled
  - Download the service account key as `credentials.json`
  - Share all three spreadsheets with the service account email

## Installation

1. **Clone the repository**

   ```bash
   git clone https://github.com/air17/matchmaker-bot.git
   cd matchmaker-bot
   ```

2. **Create and activate a virtual environment**

   ```bash
   python -m venv .venv
   source .venv/bin/activate  # On Windows: .venv\Scripts\activate
   ```

3. **Install dependencies**

   ```bash
   pip install -r requirements.txt
   ```

4. **Configure environment variables**

   Copy the example file and fill in the required values:

   ```bash
   cp .env.example .env
   ```

   Edit `.env`:

   | Variable | Description |
   |---|---|
   | `BOT_TOKEN` | Telegram bot token from BotFather |
   | `GOOGLE_CREDENTIALS_FILE` | Path to the service account JSON key (default: `credentials.json`) |
   | `SPREADSHEET_A_ID` | Google Sheet ID for questions input |
   | `SPREADSHEET_B_ID` | Google Sheet ID for user roster and per-question answers |
   | `SPREADSHEET_C_ID` | Google Sheet ID for match results output |
   | `INITIAL_ADMIN_ID` | Telegram user ID of the first admin (seeded on startup) |
   | `INITIAL_ADMIN_USERNAME` | Telegram username of the first admin |

5. **Place `credentials.json`** (Google service account key) in the project root (or the path set in `GOOGLE_CREDENTIALS_FILE`).

6. **Set up Google Sheets**

   - **Spreadsheet A** — questions sheet with columns: `Question_Text`, `Option_1`, `Option_2`, …
   - **Spreadsheet B** — user roster and per-question answers; tabs are created automatically by the bot.
   - **Spreadsheet C** — match results output; tabs are created automatically by the bot.

7. **Run the bot**

   ```bash
   python bot.py
   ```

## Usage

### User flow

```
/start → enter name → choose gender → choose preference → answer questions → matched!
```

User statuses progress through: `pending` → `registering` → `answering` → `complete`

### Admin commands

| Command | Description |
|---|---|
| `/update` | Import questions and answers from Sheets, then publish results |
| `/sync` | Force a full match recalculation and publish results |
| `/unlock` | Unlock the next question and notify users who can answer it |
| `/lock` | Lock all questions |
| `/reset_user <@username\|id>` | Remove a user from DB and Sheets, recalculate matches |
| `/add_admin <user_id> <username>` | Grant admin privileges to a user |
| `/list_admins` | List all current admins |

## Architecture

| File | Role |
|---|---|
| `bot.py` | Opens SQLite, starts the worker, and polls Telegram |
| `database.py` | Manages SQLite, migrations, the question cache, and the persistent queue |
| `handlers.py` | Handles Telegram commands, registration, and the questionnaire |
| `matching.py` | Scores user pairs and sorts the results |
| `google_sheets.py` | Batches reads and writes and caches sheet metadata |
| `sync_worker.py` | Replays queued operations and publishes the latest data |
| `config.py` | Reads configuration from the environment |
| `update_tops.py` | Queues a full recalculation and can run the worker when the bot is offline |

## Upgrades and synchronization

Keep the existing `matchmaking.db` and install the new dependencies before starting the bot.
The bot upgrades the SQLite schema on startup.
The bot stores accepted answers and their synchronization jobs in the same transaction.
The worker resumes unfinished jobs after a process restart.

SQLite uses WAL, `synchronous=NORMAL`, and a five-second busy timeout.
WAL with `NORMAL` protects consistency but may lose recent commits after a power failure.

`/update` imports administrator edits to questions and answers.
The worker stores the last confirmed value for each answer in SQLite.
When the Sheet still has that value, the worker exports a newer local answer.
A different nonblank Sheet value wins automatically during import or conflicting export.
The worker keeps the latest superseded local answer in SQLite and sends no conflict prompt.
When an older queued answer has no known baseline, the worker keeps the existing nonblank Sheet value.
Empty cells continue to be skipped during import.
Question tabs follow the order in Spreadsheet A and keep their answers when the questions move.
The summary uses mutual preferences, while personal sheets include all completed participants.

The worker updates existing answer rows by the participant's registration name.
The worker honors Google's request pacing and retries temporary failures with backoff.
Permanent failures stay in the queue.
After correcting the error, run `python update_tops.py --retry-failed` to queue those jobs again.

The default request limits are 1,500,000 bytes and 100 operations per batch.
Set `GOOGLE_BATCH_MAX_BYTES` and `GOOGLE_BATCH_MAX_OPERATIONS` to tune them.
Allow at least four operations per batch so a question tab can be created with formatting.
`GOOGLE_METADATA_TTL` and `GOOGLE_TIMEOUT` use seconds.
`DB_FILE` defaults to `matchmaking.db`.

## Development

The tests use temporary SQLite files and simulated Telegram and Google Sheets calls.

```bash
python -m unittest discover -s tests -v
ruff check --target-version py310 .
ruff format --check --target-version py310 .
```

## License

MIT
