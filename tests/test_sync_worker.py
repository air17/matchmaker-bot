import asyncio
import tempfile
import time
import unittest
from pathlib import Path
from unittest.mock import AsyncMock, patch

import requests
from gspread.exceptions import APIError

from database import Database
from sync_worker import SyncWorker, classify_error, worker_lock


def api_error(status, **headers):
    response = requests.Response()
    response.status_code = status
    response._content = b'{"error":{"code":429,"message":"private response","status":"RESOURCE_EXHAUSTED"}}'
    response.headers.update(headers)
    return APIError(response)


class WorkerTest(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.db = Database(Path(directory.name) / "matchmaking.db")
        await self.db.open()
        await self.db.force_match_sync()
        self.addAsyncCleanup(self.db.close)
        self.sheets = AsyncMock()
        self.worker = SyncWorker(self.db, self.sheets, poll_interval=0.01)

    async def test_permanent_failure_is_kept_with_safe_reason(self):
        self.sheets.publish_matches.side_effect = api_error(403)
        with self.assertLogs("sync_worker", level="WARNING") as logs:
            self.assertTrue(await self.worker.run_once())
        async with self.db.get_db() as conn:
            (row,) = await conn.execute_fetchall(
                "SELECT status, attempts, last_error FROM sync_jobs"
            )
        self.assertEqual(tuple(row), ("failed", 1, "HTTP 403"))
        self.assertNotIn("private response", " ".join(logs.output))
        failed = await self.db.retry_failed_jobs()
        self.assertEqual(len(failed), 1)
        self.sheets.publish_matches.side_effect = None
        self.assertTrue(await self.worker.run_once())
        self.assertEqual(await self.db.job_statuses(failed), {})

    async def test_retry_after_holds_new_jobs_and_recovers(self):
        self.sheets.publish_matches.side_effect = api_error(
            429, **{"Retry-After": "15"}
        )
        before = time.time()
        with self.assertLogs("sync_worker", level="WARNING"):
            await self.worker.run_once()
        job_id = await self.db.force_match_sync()
        self.assertFalse(await self.worker.run_once())
        async with self.db.get_db(write=True) as conn:
            (old,) = await conn.execute_fetchall(
                "SELECT available_at, status FROM sync_jobs WHERE id < ?", (job_id,)
            )
            await conn.execute("UPDATE sync_jobs SET available_at = 0")
        self.assertGreaterEqual(old["available_at"], before + 15)
        self.assertEqual(old["status"], "pending")
        self.worker._quota_until = 0
        self.sheets.publish_matches.side_effect = None
        self.assertTrue(await self.worker.run_once())
        self.assertEqual(await self.db.job_statuses((job_id,)), {})

    async def test_changes_during_google_request_keep_new_job(self):
        started = asyncio.Event()
        release = asyncio.Event()

        async def publish(_):
            started.set()
            await release.wait()

        self.sheets.publish_matches.side_effect = publish
        task = asyncio.create_task(self.worker.run_once())
        try:
            await asyncio.wait_for(started.wait(), 1)
            new_job = await self.db.force_match_sync()
            self.assertEqual(
                await self.db.job_statuses((new_job,)), {new_job: "pending"}
            )
        finally:
            release.set()
            await task
        self.assertEqual(await self.db.job_statuses((new_job,)), {new_job: "pending"})
        self.assertTrue(await self.worker.run_once())
        self.assertEqual(self.sheets.publish_matches.await_count, 2)

    async def test_new_user_updates_only_related_pairs_and_deletion_clears_them(self):
        await self.db.import_sheets([{"text": "Q", "options": ["A"]}], [])
        await self.db.unlock_next_question()
        version = (await self.db.question_catalog()).version

        async def finish(uid):
            await self.db.register_user(uid, None)
            await self.db.set_name(uid, f"User {uid}", None)
            await self.db.set_gender(uid, "male")
            await self.db.set_looking_for(uid, "all")
            await self.db.save_answer_and_enqueue_sync(
                uid, "Q", "A", catalog_version=version
            )

        await finish(2)
        await finish(1)
        await self.worker._sync_matches()
        await finish(3)
        with patch(
            "matching.recalculate_all_matches",
            side_effect=AssertionError("unexpected rebuild"),
        ):
            await self.worker._sync_matches()
            self.assertEqual(len(await self.db.get_matches_for_user(3)), 2)
            await self.db.delete_user(3)
            await self.worker._sync_matches()
        self.assertEqual(len(await self.db.get_matches_for_user(1)), 1)
        self.assertEqual(await self.db.get_matches_for_user(3), [])

    def test_backoff_progression_and_single_worker_lock(self):
        with patch("sync_worker.random.uniform", return_value=0):
            delays = [
                classify_error(requests.ReadTimeout(), attempt, time.time())[1]
                for attempt in range(1, 11)
            ]
        self.assertEqual(delays, [2, 4, 8, 16, 32, 60, 120, 240, 300, 300])
        with worker_lock(self.db.path) as first, worker_lock(self.db.path) as second:
            self.assertTrue(first)
            self.assertFalse(second)
