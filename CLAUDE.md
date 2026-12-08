# Matchmaker Bot

Install dependencies with `pip install -r requirements.txt`.
Start the bot with `python bot.py`.
Run local tests with `python -m unittest discover -s tests -v`.
The tests simulate Telegram and Google Sheets and use temporary SQLite files.

## Data flow

- Spreadsheet A provides `Question_Text` and `Option_*` columns.
- Spreadsheet B holds `Пользователи` and `Вопрос N` tabs.
- Spreadsheet C holds `Топ мэтчей` and `Топ <name>` tabs.
- SQLite stores registration state, answers, sync jobs, and cached match pairs.

The bot registers synchronization jobs in the same transaction as the corresponding SQLite changes.
Keep network requests outside SQLite transactions.
The worker takes a snapshot before publishing and acknowledges only the jobs it claimed.
The worker tracks permanent failures in SQLite and sanitizes log messages.

`/update` imports questions and answers.
Keep the confirmed Sheet value and attempted exports in SQLite.
If a manual Sheet edit conflicts with a queued answer, apply the Sheet value silently.
Keep the latest superseded local answer in SQLite and remove it when deleting its user or question.
`/sync` enqueues a full recalculation.
Deletes remove the user's answers and cached pairs and enqueue Sheets cleanup.
The summary applies mutual preferences.
The personal sheets include every other completed participant.

Question callbacks include a catalog revision.
Older answer buttons can also work after a restart if the question and options match.
Registration uses aiogram's memory storage, so users can resume that step with `/start`.
