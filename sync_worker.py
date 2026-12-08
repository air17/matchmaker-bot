import asyncio
import json
import logging
import os
import random
import time
from contextlib import contextmanager
from datetime import timezone
from email.utils import parsedate_to_datetime
from pathlib import Path

import requests
from aiosqlite import Error as SQLiteError
from google.auth.exceptions import RefreshError, TransportError
from gspread.exceptions import APIError

import config
import matching
from google_sheets import AnswerChanged, StaleMetadata, match_tables

logger = logging.getLogger(__name__)
RETRY_DELAYS = (2, 4, 8, 16, 32, 60, 120, 240, 300)


@contextmanager
def worker_lock(path):
    """Keep the bot and the maintenance entry point from writing Sheets simultaneously."""
    lock_path = Path(str(Path(path).resolve()) + ".sync.lock")
    with lock_path.open("a+b") as lock:
        if not lock.tell():
            lock.write(b"0")
            lock.flush()
        lock.seek(0)
        try:
            if os.name == "nt":
                import msvcrt

                msvcrt.locking(lock.fileno(), msvcrt.LK_NBLCK, 1)
            else:
                import fcntl

                fcntl.flock(lock.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        except (BlockingIOError, PermissionError):
            yield False
        except OSError as error:
            if os.name != "nt" or error.errno != 13:
                raise
            yield False
        else:
            yield True


def _retry_after(value, now):
    if not value:
        return 0
    try:
        return max(0, float(value))
    except ValueError:
        try:
            date = parsedate_to_datetime(value)
            if date.tzinfo is None:
                date = date.replace(tzinfo=timezone.utc)
            return max(0, date.timestamp() - now)
        except (ValueError, TypeError, OverflowError):
            return 0


def classify_error(error, attempts, now):
    """Return a safe diagnostic and an optional delay until the next attempt."""
    retry_after = 0
    if isinstance(error, APIError):
        code = error.response.status_code
        reason = f"HTTP {code}"
        temporary = code in (408, 429, 500, 502, 503, 504)
        retry_after = _retry_after(error.response.headers.get("Retry-After"), now)
    else:
        reason = type(error).__name__
        temporary = isinstance(
            error,
            (
                TimeoutError,
                asyncio.TimeoutError,
                requests.Timeout,
                requests.ConnectionError,
                requests.exceptions.ChunkedEncodingError,
                TransportError,
            ),
        )
        if isinstance(error, RefreshError):
            temporary = error.retryable
        if isinstance(error, StaleMetadata):
            temporary = attempts == 1
    if not temporary:
        return reason, None
    delay = RETRY_DELAYS[min(attempts - 1, len(RETRY_DELAYS) - 1)]
    return reason, max(min(300, delay + random.uniform(0, 0.5)), retry_after)


def _calculate_pairs(full, dirty, users, questions, answers):
    if full:
        pairs = matching.recalculate_all_matches(users, questions, answers)
    else:
        pairs = matching.recalculate_changed_matches(dirty, users, questions, answers)
    return [(a, b, score, json.dumps(questions)) for a, b, score, questions in pairs]


def _prepare_tables(users, rows):
    pairs = (
        (a, b, score, tuple(json.loads(questions))) for a, b, score, questions in rows
    )
    return match_tables(users, *matching.format_matches(users, pairs))


class SyncWorker:
    def __init__(self, database, sheets, *, poll_interval=config.SYNC_POLL_INTERVAL):
        self.db = database
        self.sheets = sheets
        self.poll_interval = poll_interval
        self._stop = asyncio.Event()
        self._operation = asyncio.Lock()
        self._quota_until = 0

    def stop(self):
        self._stop.set()

    async def run(self):
        await self.db.recover_jobs()
        while not self._stop.is_set():
            try:
                if await self.run_once():
                    continue
            except SQLiteError as error:
                # The only claimant can safely recover interrupted SQLite status writes.
                logger.error("Sync queue unavailable (%s)", type(error).__name__)
                try:
                    await self.db.recover_jobs()
                except SQLiteError as recovery_error:
                    logger.error(
                        "Sync queue recovery failed (%s)", type(recovery_error).__name__
                    )
            try:
                await asyncio.wait_for(self._stop.wait(), timeout=self.poll_interval)
            except asyncio.TimeoutError:
                pass

    async def run_once(self):
        async with self._operation:
            if time.monotonic() < self._quota_until:
                return False
            jobs = await self.db.claim_jobs(time.time())
            if not jobs:
                return False
            try:
                completed = await self._process(jobs)
            except SQLiteError:
                raise
            except Exception as error:  # noqa: BLE001 - keep failed jobs and sanitize diagnostics.
                await self._record_failure(jobs, error)
            else:
                if completed:
                    await self.db.finish_jobs(jobs)
                else:
                    await self.db.reschedule_jobs(
                        [
                            (
                                "pending",
                                job.attempts,
                                time.time() + self.poll_interval,
                                None,
                                job.id,
                            )
                            for job in jobs
                        ]
                    )
            return True

    async def _record_failure(self, jobs, error):
        now = time.time()
        updates = []
        for job in jobs:
            attempts = job.attempts + 1
            reason, delay = classify_error(error, attempts, now)
            if reason == "HTTP 429" and delay is not None:
                self._quota_until = max(self._quota_until, time.monotonic() + delay)
            status = "pending" if delay is not None else "failed"
            updates.append((status, attempts, now + (delay or 0), reason, job.id))
        await self.db.reschedule_jobs(updates)
        logger.warning(
            "Sync operation %s (%d jobs): %s", jobs[0].kind, len(jobs), updates[0][3]
        )

    async def _process(self, jobs):
        kind = jobs[0].kind
        if kind == "sync_answer":
            keys = dict.fromkeys(
                (job.payload["user_id"], job.payload["question_text"]) for job in jobs
            )
            exports = await self.db.get_answer_exports(keys)
            questions = (await self.db.question_catalog()).all
            if exports:
                try:
                    written = await self.sheets.upsert_answers(
                        questions, exports, reconcile=self.db.prepare_answer_exports
                    )
                except AnswerChanged:
                    return False
                await self.db.confirm_answer_exports(written)
        elif kind == "sync_roster":
            if any(job.payload.get("ensure_questions") for job in jobs):
                await self.sheets.ensure_question_sheets(
                    (await self.db.question_catalog()).all
                )
            await self.sheets.update_user_roster(await self.db.get_all_users())
        elif kind == "delete_user":
            await self.sheets.clear_users_from_sheets(
                [job.payload for job in jobs], await self.db.get_all_users()
            )
        elif kind == "sync_matches":
            return await self._sync_matches()
        else:
            raise ValueError("Unknown sync job type")
        return True

    async def _sync_matches(self):
        version, full, dirty, users, questions, answers = await self.db.match_snapshot()
        if full or dirty:
            pairs = await asyncio.to_thread(
                _calculate_pairs, full, dirty, users, questions, answers
            )
            if not await self.db.apply_matches(version, full, dirty, pairs):
                return False
        rows = await self.db.match_rows(version)
        if rows is None:
            return False
        tables = await asyncio.to_thread(_prepare_tables, users, rows)
        if not await self.db.matches_current(version):
            return False
        await self.sheets.publish_matches(tables)
        return True

    async def import_from_sheets(self):
        async with self._operation:
            if time.monotonic() < self._quota_until:
                raise SheetsQuotaCooldown()
            questions = await self.sheets.sync_questions()
            if not questions:
                return 0, 0, ()
            answers = await self.sheets.sync_answers(questions)
            ids, imported = await self.db.import_sheets(questions, answers)
            return len(questions), imported, ids

    async def wait_for(self, ids, timeout=30):
        deadline = time.monotonic() + timeout
        while True:
            statuses = await self.db.job_statuses(ids)
            if not statuses:
                return "done"
            if "failed" in statuses.values():
                return "failed"
            if time.monotonic() >= deadline:
                return "pending"
            await asyncio.sleep(
                min(self.poll_interval, max(0, deadline - time.monotonic()))
            )


class SheetsQuotaCooldown(Exception):
    pass
