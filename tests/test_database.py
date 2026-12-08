import sqlite3
import tempfile
import time
import unittest
from pathlib import Path

from database import Database


class DatabaseTest(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.path = Path(directory.name) / "matchmaking.db"
        self.db = Database(self.path)
        self.addAsyncCleanup(self.db.close)

    async def _register(self, uid, name):
        await self.db.register_user(uid, None)
        self.assertTrue(await self.db.set_name(uid, name, None))
        self.assertTrue(await self.db.set_gender(uid, "male"))
        self.assertTrue(await self.db.set_looking_for(uid, "all"))

    async def test_migrate_existing_database_without_deleting_data(self):
        with sqlite3.connect(self.path) as conn:
            conn.executescript("""
                CREATE TABLE questions (question_text TEXT PRIMARY KEY, options TEXT);
                INSERT INTO questions VALUES ('Первый', '["A"]'), ('Второй', '["B"]');
                CREATE TABLE users (user_id INTEGER PRIMARY KEY, name TEXT, username TEXT,
                    gender TEXT, looking_for TEXT, status TEXT);
                INSERT INTO users VALUES (5, 'Legacy', NULL, 'male', 'all', 'complete');
                CREATE TABLE answers (user_id INTEGER, question_text TEXT, answer_text TEXT,
                    PRIMARY KEY (user_id, question_text));
                INSERT INTO answers VALUES (5, 'Первый', 'A');
            """)
        await self.db.open()
        self.assertEqual(await self.db.get_user_answers(5), {"Первый": "A"})
        catalog = await self.db.question_catalog()
        self.assertEqual(list(catalog.indices), ["Первый", "Второй"])
        self.assertTrue(catalog.has_locked)
        self.assertTrue((await self.db.match_snapshot())[1])
        self.assertEqual(
            (await self.db.claim_jobs(time.time()))[0].kind, "sync_matches"
        )

    async def test_save_and_queue_rollback_and_recovery(self):
        await self.db.open()
        await self.db.import_sheets([{"text": "Q", "options": ["A"]}], [])
        await self.db.unlock_next_question()
        await self._register(7, "User")
        version = (await self.db.question_catalog()).version
        async with self.db.get_db(write=True) as conn:
            await conn.execute("""
                CREATE TRIGGER break_queue BEFORE INSERT ON sync_jobs
                WHEN NEW.job_type = 'sync_answer' BEGIN SELECT RAISE(ABORT, 'queue failed'); END
            """)
        with self.assertRaises(sqlite3.IntegrityError):
            await self.db.save_answer_and_enqueue_sync(
                7, "Q", "A", catalog_version=version
            )
        self.assertEqual(await self.db.get_user_answers(7), {})
        self.assertEqual((await self.db.get_user(7))["status"], "answering")
        async with self.db.get_db(write=True) as conn:
            await conn.execute("DROP TRIGGER break_queue")
        self.assertTrue(
            await self.db.save_answer_and_enqueue_sync(
                7, "Q", "A", catalog_version=version
            )
        )
        self.assertEqual((await self.db.get_user(7))["status"], "complete")
        async with self.db.get_db(write=True) as conn:
            await conn.execute(
                "UPDATE sync_jobs SET status='processing' WHERE job_type='sync_answer'"
            )
        await self.db.close()
        await self.db.open()
        await self.db.recover_jobs()
        async with self.db.get_db() as conn:
            rows = await conn.execute_fetchall(
                "SELECT status FROM sync_jobs WHERE job_type='sync_answer'"
            )
        self.assertEqual([row[0] for row in rows], ["pending"])

    async def test_import_preserves_queued_answer_and_invalidates_changed_order(self):
        await self.db.open()
        questions = [
            {"text": q, "options": ["new", "old"]} for q in ["First", "Second"]
        ]
        await self.db.import_sheets(questions, [])
        await self.db.unlock_next_question()
        await self._register(9, "Local")
        old_catalog = await self.db.question_catalog()
        await self.db.save_answer_and_enqueue_sync(
            9, "First", "new", catalog_version=old_catalog.version
        )
        await self.db.import_sheets(
            questions[::-1],
            [
                {"name": "Local", "question_text": "First", "answer_text": "old"},
                {"name": "Local", "question_text": "Second", "answer_text": "old"},
            ],
        )
        self.assertEqual(
            await self.db.get_user_answers(9), {"First": "new", "Second": "old"}
        )
        new_catalog = await self.db.question_catalog()
        self.assertEqual(new_catalog.indices, {"Second": 0, "First": 1})
        self.assertEqual([q.text for q in new_catalog.unlocked], ["First"])
        self.assertNotEqual(old_catalog.version, new_catalog.version)
        self.assertFalse(
            await self.db.save_answer_and_enqueue_sync(
                9, "First", "old", catalog_version=old_catalog.version
            )
        )
        self.assertTrue((await self.db.match_snapshot())[1])

    async def test_import_of_known_answers_marks_only_affected_completed_users(self):
        await self.db.open()
        questions = [{"text": "Q", "options": ["A", "B"]}]
        await self.db.import_sheets(questions, [])
        await self.db.unlock_next_question()
        await self._register(10, "First")
        await self._register(11, "Second")
        async with self.db.get_db(write=True) as conn:
            await conn.execute(
                "UPDATE users SET status = 'complete' WHERE user_id = 10"
            )
        version, full, dirty, *_ = await self.db.match_snapshot()
        self.assertTrue(await self.db.apply_matches(version, full, dirty, []))
        await self.db.import_sheets(
            questions,
            [
                {"name": "First", "question_text": "Q", "answer_text": "A"},
                {"name": "Second", "question_text": "Q", "answer_text": "B"},
            ],
        )
        _, full, dirty, *_ = await self.db.match_snapshot()
        self.assertFalse(full)
        self.assertEqual(dirty, {10})

    async def test_stale_match_computation_cannot_clear_dirty_state(self):
        await self.db.open()
        old_version = (await self.db.match_snapshot())[0]
        await self.db.force_match_sync()
        self.assertFalse(await self.db.apply_matches(old_version, True, set(), []))
        self.assertTrue((await self.db.match_snapshot())[1])

    async def test_claim_coalesces_new_roster_jobs_and_keeps_later_ids(self):
        await self.db.open()
        async with self.db.get_db(write=True) as conn:
            await conn.execute("DELETE FROM sync_jobs")
            first = await self.db._enqueue(conn, "sync_roster")
            second = await self.db._enqueue(conn, "sync_roster", delay=2)
        jobs = await self.db.claim_jobs(time.time())
        self.assertEqual([j.id for j in jobs], [first, second])
        async with self.db.get_db(write=True) as conn:
            third = await self.db._enqueue(conn, "sync_roster")
        await self.db.finish_jobs(jobs)
        self.assertEqual(
            await self.db.job_statuses((first, second, third)), {third: "pending"}
        )

    async def test_name_is_reserved_until_deletion_reaches_sheets(self):
        await self.db.open()
        await self._register(4, "Name")
        jobs = await self.db.delete_user(4)
        self.assertTrue(jobs)
        await self.db.register_user(7, None)
        self.assertFalse(await self.db.set_name(7, "Name", None))
        self.assertIsNone(await self.db.get_user(4))
