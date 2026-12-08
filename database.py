import asyncio
import json
import time
from contextlib import asynccontextmanager
from dataclasses import dataclass

import aiosqlite

import config

SCHEMA = """
CREATE TABLE IF NOT EXISTS admins (user_id INTEGER PRIMARY KEY, username TEXT);
CREATE TABLE IF NOT EXISTS users (
    user_id INTEGER PRIMARY KEY, name TEXT, username TEXT, gender TEXT,
    looking_for TEXT, status TEXT DEFAULT 'pending'
);
CREATE TABLE IF NOT EXISTS questions (
    question_text TEXT PRIMARY KEY, options TEXT, is_unlocked INTEGER DEFAULT 0
);
CREATE TABLE IF NOT EXISTS answers (
    user_id INTEGER, question_text TEXT, answer_text TEXT,
    PRIMARY KEY (user_id, question_text),
    FOREIGN KEY (user_id) REFERENCES users (user_id),
    FOREIGN KEY (question_text) REFERENCES questions (question_text)
);
CREATE TABLE IF NOT EXISTS sync_jobs (
    id INTEGER PRIMARY KEY AUTOINCREMENT, job_type TEXT NOT NULL, payload TEXT NOT NULL,
    status TEXT NOT NULL DEFAULT 'pending', attempts INTEGER NOT NULL DEFAULT 0,
    created_at REAL NOT NULL, available_at REAL NOT NULL, last_error TEXT
);
CREATE TABLE IF NOT EXISTS match_state (
    id INTEGER PRIMARY KEY CHECK (id = 1), version INTEGER NOT NULL,
    full_rebuild INTEGER NOT NULL, question_version INTEGER NOT NULL
);
CREATE TABLE IF NOT EXISTS dirty_matches (user_id INTEGER PRIMARY KEY);
CREATE TABLE IF NOT EXISTS user_matches (
    user_id_a INTEGER NOT NULL, user_id_b INTEGER NOT NULL, score INTEGER NOT NULL,
    matched_questions TEXT NOT NULL, PRIMARY KEY (user_id_a, user_id_b),
    CHECK (user_id_a < user_id_b)
);
CREATE INDEX IF NOT EXISTS idx_matches_user_b ON user_matches(user_id_b);
CREATE INDEX IF NOT EXISTS idx_sync_jobs_pending ON sync_jobs(status, available_at, id);
CREATE INDEX IF NOT EXISTS idx_sync_jobs_user
    ON sync_jobs(json_extract(payload, '$.user_id'), id)
    WHERE job_type IN ('sync_answer', 'delete_user');
CREATE INDEX IF NOT EXISTS idx_users_status ON users(status);
CREATE INDEX IF NOT EXISTS idx_users_name ON users(name);
CREATE INDEX IF NOT EXISTS idx_answers_question ON answers(question_text);
"""

SET_ANSWER = """
INSERT INTO answers (user_id, question_text, answer_text) VALUES (?, ?, ?)
ON CONFLICT (user_id, question_text) DO UPDATE SET answer_text = excluded.answer_text
WHERE answers.answer_text IS NOT excluded.answer_text
"""


SAVE_SHEET_STATE = """
INSERT INTO answer_sheet_state (user_id, question_text, confirmed_answer, attempts, superseded_answer)
VALUES (?, ?, ?, ?, ?)
ON CONFLICT (user_id, question_text) DO UPDATE SET
    confirmed_answer = excluded.confirmed_answer,
    attempts = excluded.attempts,
    superseded_answer = COALESCE(excluded.superseded_answer, answer_sheet_state.superseded_answer)
"""


@dataclass(frozen=True)
class AnswerExport:
    user_id: int
    question_text: str
    name: str
    username: str | None

    @property
    def key(self):
        return self.user_id, self.question_text


@dataclass(frozen=True)
class Question:
    text: str
    options: tuple[str, ...]
    is_unlocked: bool


@dataclass(frozen=True)
class QuestionCatalog:
    all: tuple[Question, ...]
    unlocked: tuple[Question, ...]
    indices: dict[str, int]
    has_locked: bool
    version: int


@dataclass(frozen=True)
class Job:
    id: int
    kind: str
    payload: dict
    attempts: int


class Database:
    def __init__(self, path):
        self.path = path
        self._conn = None
        self._lock = asyncio.Lock()
        self._catalog = None

    async def open(self):
        self._conn = await aiosqlite.connect(self.path, isolation_level=None)
        self._conn.row_factory = aiosqlite.Row
        try:
            for pragma in (
                "busy_timeout = 5000",
                "journal_mode = WAL",
                "synchronous = NORMAL",
            ):
                await self._conn.execute(f"PRAGMA {pragma}")
            await self._conn.executescript(SCHEMA)
            async with self.get_db(write=True) as conn:
                columns = {
                    row["name"]
                    for row in await conn.execute_fetchall(
                        "PRAGMA table_info(questions)"
                    )
                }
                if "is_unlocked" not in columns:
                    await conn.execute(
                        "ALTER TABLE questions ADD COLUMN is_unlocked INTEGER DEFAULT 0"
                    )
                if "position" not in columns:
                    await conn.execute(
                        "ALTER TABLE questions ADD COLUMN position INTEGER"
                    )
                    await conn.execute("UPDATE questions SET position = rowid")
                await conn.execute(
                    "CREATE INDEX IF NOT EXISTS idx_questions_position ON questions(position)"
                )
                await self._migrate_answer_sheet_state(conn)
                initialized = await conn.execute(
                    "INSERT OR IGNORE INTO match_state VALUES (1, 0, 1, 0)"
                )
                if initialized.rowcount and await self._one(
                    conn, "SELECT 1 FROM users WHERE status = 'complete' LIMIT 1"
                ):
                    await self._enqueue(conn, "sync_matches")
        except BaseException:
            await self.close()
            raise

    async def _migrate_answer_sheet_state(self, conn):
        if await self._one(
            conn,
            """
            SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = 'answer_sheet_state'
        """,
        ):
            return
        await conn.execute("""
            CREATE TABLE answer_sheet_state (
                user_id INTEGER NOT NULL,
                question_text TEXT NOT NULL,
                confirmed_answer TEXT,
                attempts TEXT NOT NULL DEFAULT '[]',
                superseded_answer TEXT,
                PRIMARY KEY (user_id, question_text)
            )
        """)
        # Previous versions have no persisted baseline. Keep the existing local
        # value as the starting point only when no older export is unresolved.
        await conn.execute("""
            INSERT INTO answer_sheet_state (user_id, question_text, confirmed_answer)
            SELECT a.user_id, a.question_text, a.answer_text
            FROM answers a
            WHERE NOT EXISTS (
                SELECT 1 FROM sync_jobs j WHERE j.job_type = 'sync_answer'
                AND json_extract(j.payload, '$.user_id') = a.user_id
                AND json_extract(j.payload, '$.question_text') = a.question_text
            )
        """)

    async def close(self):
        if self._conn is not None:
            await self._conn.close()
            self._conn = None
            self._catalog = None

    @asynccontextmanager
    async def get_db(self, *, write=False):
        async with self._lock:
            conn = self._conn
            if write:
                try:
                    await conn.execute("BEGIN IMMEDIATE")
                    yield conn
                    await conn.commit()
                except BaseException:
                    await conn.rollback()
                    raise
            else:
                yield conn

    @staticmethod
    async def _one(conn, sql, params=()):
        async with conn.execute(sql, params) as cursor:
            return await cursor.fetchone()

    @staticmethod
    async def _enqueue(conn, kind, payload=None, *, delay=0):
        now = time.time()
        row = await conn.execute_insert(
            "INSERT INTO sync_jobs(job_type, payload, created_at, available_at) VALUES (?, ?, ?, ?)",
            (kind, json.dumps(payload or {}, ensure_ascii=False), now, now + delay),
        )
        return row[0]

    async def add_admin(self, user_id, username):
        async with self.get_db(write=True) as conn:
            await conn.execute(
                "INSERT OR IGNORE INTO admins VALUES (?, ?)", (user_id, username)
            )

    async def is_admin(self, user_id):
        async with self.get_db() as conn:
            return bool(
                await self._one(
                    conn, "SELECT 1 FROM admins WHERE user_id = ?", (user_id,)
                )
            )

    async def get_all_admins(self):
        async with self.get_db() as conn:
            return [
                dict(row)
                for row in await conn.execute_fetchall(
                    "SELECT * FROM admins ORDER BY user_id"
                )
            ]

    async def get_user(self, user_id):
        async with self.get_db() as conn:
            row = await self._one(
                conn, "SELECT * FROM users WHERE user_id = ?", (user_id,)
            )
            return dict(row) if row else None

    async def get_all_users(self):
        async with self.get_db() as conn:
            return [
                dict(row)
                for row in await conn.execute_fetchall(
                    "SELECT * FROM users ORDER BY user_id"
                )
            ]

    async def register_user(self, user_id, username):
        async with self.get_db(write=True) as conn:
            await conn.execute(
                "INSERT OR IGNORE INTO users (user_id, name, username, status) VALUES (?, 'Pending', ?, 'registering')",
                (user_id, username),
            )

    async def set_name(self, user_id, name, username):
        async with self.get_db(write=True) as conn:
            if await self._one(
                conn,
                "SELECT 1 FROM users WHERE name = ? AND user_id != ?",
                (name, user_id),
            ):
                return False
            if await self._one(
                conn,
                """
                SELECT 1 FROM sync_jobs WHERE job_type = 'delete_user'
                AND json_extract(payload, '$.name') = ?
            """,
                (name,),
            ):
                return False
            result = await conn.execute(
                """UPDATE users SET name = ?, username = ?, status = 'pending'
                   WHERE user_id = ? AND status IN ('registering', 'pending') AND COALESCE(gender, '') = ''""",
                (name, username, user_id),
            )
            if not result.rowcount:
                return False
            await self._enqueue(
                conn, "sync_roster", delay=config.SYNC_COALESCE_INTERVAL
            )
            return True

    async def set_gender(self, user_id, gender):
        async with self.get_db(write=True) as conn:
            result = await conn.execute(
                """UPDATE users SET gender = ?, status = 'pending'
                   WHERE user_id = ? AND name IS NOT NULL AND name != 'Pending'
                   AND COALESCE(gender, '') = '' AND status IN ('registering', 'pending')""",
                (gender, user_id),
            )
            if result.rowcount:
                await self._enqueue(
                    conn, "sync_roster", delay=config.SYNC_COALESCE_INTERVAL
                )
            return bool(result.rowcount)

    async def set_looking_for(self, user_id, looking_for):
        async with self.get_db(write=True) as conn:
            result = await conn.execute(
                """UPDATE users SET looking_for = ?, status = 'answering'
                   WHERE user_id = ? AND COALESCE(gender, '') != '' AND COALESCE(looking_for, '') = ''
                   AND status IN ('registering', 'pending')""",
                (looking_for, user_id),
            )
            if result.rowcount:
                await self._enqueue(
                    conn, "sync_roster", delay=config.SYNC_COALESCE_INTERVAL
                )
            return bool(result.rowcount)

    async def delete_user(self, user_id):
        async with self.get_db(write=True) as conn:
            user = await self._one(
                conn, "SELECT * FROM users WHERE user_id = ?", (user_id,)
            )
            if not user:
                return ()
            await conn.execute(
                "DELETE FROM answer_sheet_state WHERE user_id = ?", (user_id,)
            )
            await conn.execute("DELETE FROM answers WHERE user_id = ?", (user_id,))
            await conn.execute("DELETE FROM users WHERE user_id = ?", (user_id,))
            await self._delete_user_matches(conn, user_id)
            await conn.execute(
                "DELETE FROM dirty_matches WHERE user_id = ?", (user_id,)
            )
            await conn.execute(
                "UPDATE match_state SET version = version + 1 WHERE id = 1"
            )
            # A running request finishes before the worker can remove this user's rows.
            await conn.execute(
                """
                DELETE FROM sync_jobs WHERE job_type = 'sync_answer' AND status != 'processing'
                AND json_extract(payload, '$.user_id') = ?
            """,
                (user_id,),
            )
            name = user["name"]
            if name == "Pending" or await self._one(
                conn, "SELECT 1 FROM users WHERE name = ?", (name,)
            ):
                name = None
            delete_id = await self._enqueue(
                conn, "delete_user", {"user_id": user_id, "name": name}
            )
            roster_id = await self._enqueue(
                conn, "sync_roster", delay=config.SYNC_COALESCE_INTERVAL
            )
            match_id = await self._enqueue(
                conn, "sync_matches", delay=config.SYNC_COALESCE_INTERVAL
            )
            return delete_id, roster_id, match_id

    async def _get_catalog(self, conn):
        if self._catalog is None:
            entries = await conn.execute_fetchall(
                "SELECT * FROM questions ORDER BY position, rowid"
            )
            version = (
                await self._one(conn, "SELECT question_version FROM match_state")
            )[0]
            questions = tuple(
                Question(
                    row["question_text"],
                    tuple(json.loads(row["options"])),
                    bool(row["is_unlocked"]),
                )
                for row in entries
            )
            unlocked = tuple(question for question in questions if question.is_unlocked)
            self._catalog = QuestionCatalog(
                questions,
                unlocked,
                {q.text: i for i, q in enumerate(questions)},
                len(unlocked) < len(questions),
                version,
            )
        return self._catalog

    async def question_catalog(self):
        async with self.get_db() as conn:
            return await self._get_catalog(conn)

    async def unlock_next_question(self):
        async with self.get_db(write=True) as conn:
            catalog = await self._get_catalog(conn)
            question = next((q for q in catalog.all if not q.is_unlocked), None)
            if question is None:
                return None, None, None, []
            await conn.execute(
                "UPDATE questions SET is_unlocked = 1 WHERE question_text = ?",
                (question.text,),
            )
            self._catalog = None
            users = await conn.execute_fetchall(
                """
                SELECT u.user_id FROM users u WHERE u.status = 'answering'
                AND NOT EXISTS (
                    SELECT 1 FROM questions q WHERE q.is_unlocked = 1 AND q.question_text != ?
                    AND NOT EXISTS (
                        SELECT 1 FROM answers a WHERE a.user_id = u.user_id AND a.question_text = q.question_text
                    )
                ) AND NOT EXISTS (
                    SELECT 1 FROM answers a WHERE a.user_id = u.user_id AND a.question_text = ?
                ) ORDER BY u.user_id
            """,
                (question.text, question.text),
            )
            return (
                question,
                catalog.indices[question.text],
                catalog.version,
                [row[0] for row in users],
            )

    async def lock_all_questions(self):
        async with self.get_db(write=True) as conn:
            await conn.execute(
                "UPDATE questions SET is_unlocked = 0 WHERE is_unlocked = 1"
            )
            self._catalog = None

    async def get_user_answers(self, user_id):
        async with self.get_db() as conn:
            return dict(
                await conn.execute_fetchall(
                    "SELECT question_text, answer_text FROM answers WHERE user_id = ?",
                    (user_id,),
                )
            )

    @staticmethod
    async def _invalidate_match_users(conn, user_ids):
        await conn.execute("UPDATE match_state SET version = version + 1 WHERE id = 1")
        await conn.executemany(
            "INSERT OR IGNORE INTO dirty_matches VALUES (?)",
            [(uid,) for uid in user_ids],
        )

    async def _mark_user_dirty(self, conn, user_id):
        await self._invalidate_match_users(conn, (user_id,))
        await self._enqueue(conn, "sync_matches", delay=config.SYNC_COALESCE_INTERVAL)

    async def _complete_if_ready(self, conn, user_id, catalog):
        if not catalog.all or catalog.has_locked:
            return False
        result = await conn.execute(
            """
            UPDATE users SET status = 'complete' WHERE user_id = ? AND status = 'answering'
            AND NOT EXISTS (
                SELECT 1 FROM questions q WHERE NOT EXISTS (
                    SELECT 1 FROM answers a WHERE a.user_id = ? AND a.question_text = q.question_text
                )
            )
        """,
            (user_id, user_id),
        )
        if result.rowcount:
            await self._mark_user_dirty(conn, user_id)
            await self._enqueue(
                conn, "sync_roster", delay=config.SYNC_COALESCE_INTERVAL
            )
        return bool(result.rowcount)

    async def complete_if_ready(self, user_id, catalog_version):
        async with self.get_db(write=True) as conn:
            catalog = await self._get_catalog(conn)
            if catalog.version != catalog_version:
                return False
            return await self._complete_if_ready(conn, user_id, catalog)

    async def save_answer_and_enqueue_sync(
        self, user_id, question_text, answer_text, *, catalog_version
    ):
        async with self.get_db(write=True) as conn:
            catalog = await self._get_catalog(conn)
            index = catalog.indices.get(question_text)
            if catalog.version != catalog_version or index is None:
                return False
            question = catalog.all[index]
            if not question.is_unlocked or answer_text not in question.options:
                return False
            user = await self._one(
                conn,
                """SELECT status FROM users WHERE user_id = ?
                   AND COALESCE(name, '') NOT IN ('', 'Pending')
                   AND COALESCE(gender, '') != '' AND COALESCE(looking_for, '') != ''""",
                (user_id,),
            )
            if not user or user["status"] not in ("answering", "complete"):
                return False
            changed = await conn.execute(
                SET_ANSWER, (user_id, question_text, answer_text)
            )
            if changed.rowcount:
                await self._enqueue(
                    conn,
                    "sync_answer",
                    {"user_id": user_id, "question_text": question_text},
                )
                if user["status"] == "complete":
                    await self._mark_user_dirty(conn, user_id)
            await self._complete_if_ready(conn, user_id, catalog)
            return True

    async def import_sheets(self, questions, answers):
        incoming = {item["text"]: tuple(item["options"]) for item in questions}
        async with self.get_db(write=True) as conn:
            catalog = await self._get_catalog(conn)
            old = {q.text: q.options for q in catalog.all}
            changed = list(old.items()) != list(incoming.items())
            if changed:
                removed = set(old) - incoming.keys()
                await conn.executemany(
                    "DELETE FROM answer_sheet_state WHERE question_text = ?",
                    [(q,) for q in removed],
                )
                await conn.executemany(
                    "DELETE FROM answers WHERE question_text = ?",
                    [(q,) for q in removed],
                )
                await conn.executemany(
                    "DELETE FROM questions WHERE question_text = ?",
                    [(q,) for q in removed],
                )
                await conn.executemany(
                    """
                    INSERT INTO questions (question_text, options, position) VALUES (?, ?, ?)
                    ON CONFLICT (question_text) DO UPDATE SET options = excluded.options, position = excluded.position
                """,
                    [
                        (q, json.dumps(options), index)
                        for index, (q, options) in enumerate(incoming.items())
                    ],
                )
                await conn.execute(
                    "UPDATE match_state SET question_version = question_version + 1 WHERE id = 1"
                )
                self._catalog = None

            users = {
                row["name"]: (row["user_id"], row["status"])
                for row in await conn.execute_fetchall(
                    "SELECT name, user_id, status FROM users ORDER BY user_id"
                )
            }
            pending = {
                (uid, question)
                for uid, question in await conn.execute_fetchall(
                    """SELECT json_extract(payload, '$.user_id'), json_extract(payload, '$.question_text')
                       FROM sync_jobs WHERE job_type = 'sync_answer'"""
                )
            }
            records = {
                (users[a["name"]][0], a["question_text"]): a["answer_text"]
                for a in answers
                if a["name"] in users and a["question_text"] in incoming
            }
            current = {}
            if records:
                current = {
                    (row["user_id"], row["question_text"]): row
                    for row in await conn.execute_fetchall("""
                        SELECT a.user_id, a.question_text, a.answer_text, s.confirmed_answer, s.attempts
                        FROM answers a LEFT JOIN answer_sheet_state s USING (user_id, question_text)
                    """)
                }
            updates, state = [], []
            for key, remote in records.items():
                previous = current.get(key)
                local = previous["answer_text"] if previous else None
                if (
                    key in pending
                    and remote != local
                    and not self._sheet_changed(previous, remote)
                ):
                    continue
                superseded = local if key in pending and local != remote else None
                state.append((*key, remote, "[]", superseded))
                if local != remote:
                    updates.append((*key, remote))
            await conn.executemany(SET_ANSWER, updates)
            await conn.executemany(SAVE_SHEET_STATE, state)
            if changed:
                await conn.execute(
                    "UPDATE match_state SET version = version + 1, full_rebuild = 1 WHERE id = 1"
                )
            else:
                completed = {
                    uid for uid, status in users.values() if status == "complete"
                }
                dirty = {uid for uid, _, _ in updates} & completed
                if dirty:
                    await self._invalidate_match_users(conn, dirty)
            roster_id = await self._enqueue(
                conn, "sync_roster", {"ensure_questions": True}
            )
            match_id = await self._enqueue(
                conn, "sync_matches", delay=config.SYNC_COALESCE_INTERVAL
            )
            return (roster_id, match_id), len(state)

    async def force_match_sync(self):
        async with self.get_db(write=True) as conn:
            await conn.execute(
                "UPDATE match_state SET version = version + 1, full_rebuild = 1 WHERE id = 1"
            )
            return await self._enqueue(conn, "sync_matches")

    async def match_snapshot(self):
        async with self.get_db() as conn:
            state = await self._one(
                conn, "SELECT version, full_rebuild FROM match_state"
            )
            catalog = await self._get_catalog(conn)
            users = await conn.execute_fetchall(
                "SELECT * FROM users WHERE status = 'complete' ORDER BY user_id"
            )
            dirty = await conn.execute_fetchall("SELECT user_id FROM dirty_matches")
            answers = (
                await conn.execute_fetchall("""
                SELECT a.* FROM answers a JOIN users u USING (user_id) WHERE u.status = 'complete'
            """)
                if state["full_rebuild"] or dirty
                else []
            )
            return (
                state["version"],
                bool(state["full_rebuild"]),
                {r[0] for r in dirty},
                users,
                catalog.all,
                answers,
            )

    @staticmethod
    async def _delete_user_matches(conn, user_id):
        await conn.execute(
            "DELETE FROM user_matches WHERE user_id_a = ? OR user_id_b = ?",
            (user_id, user_id),
        )

    async def apply_matches(self, version, full, dirty, pairs):
        async with self.get_db(write=True) as conn:
            if version != (await self._one(conn, "SELECT version FROM match_state"))[0]:
                return False
            if full:
                await conn.execute("DELETE FROM user_matches")
            else:
                for uid in dirty:
                    await self._delete_user_matches(conn, uid)
            await conn.executemany(
                """
                INSERT INTO user_matches (user_id_a, user_id_b, score, matched_questions) VALUES (?, ?, ?, ?)
            """,
                pairs,
            )
            await conn.execute("DELETE FROM dirty_matches")
            await conn.execute("UPDATE match_state SET full_rebuild = 0 WHERE id = 1")
            return True

    async def match_rows(self, version):
        async with self.get_db() as conn:
            if version == (await self._one(conn, "SELECT version FROM match_state"))[0]:
                return await conn.execute_fetchall(
                    "SELECT user_id_a, user_id_b, score, matched_questions FROM user_matches ORDER BY user_id_a, user_id_b"
                )
            return None

    async def matches_current(self, version):
        async with self.get_db() as conn:
            return (
                version == (await self._one(conn, "SELECT version FROM match_state"))[0]
            )

    async def get_matches_for_user(self, user_id):
        async with self.get_db() as conn:
            return await conn.execute_fetchall(
                """SELECT * FROM user_matches WHERE user_id_a = ? OR user_id_b = ? ORDER BY score DESC, user_id_a, user_id_b""",
                (user_id, user_id),
            )

    @staticmethod
    async def _answer_export_rows(conn, keys):
        if not keys:
            return []
        values = ", ".join("(?, ?)" for _ in keys)
        params = [value for key in keys for value in key]
        return await conn.execute_fetchall(
            f"""
            WITH requested(user_id, question_text) AS (VALUES {values})
            SELECT a.user_id, a.question_text, u.name, u.username, u.status, a.answer_text,
                   s.confirmed_answer, s.attempts
            FROM requested r
            JOIN answers a USING (user_id, question_text)
            JOIN users u USING (user_id) JOIN questions q USING (question_text)
            LEFT JOIN answer_sheet_state s USING (user_id, question_text)
            ORDER BY q.position, a.user_id
            """,
            params,
        )

    async def get_answer_exports(self, keys):
        async with self.get_db() as conn:
            return [
                AnswerExport(
                    row["user_id"],
                    row["question_text"],
                    row["name"],
                    row["username"],
                )
                for row in await self._answer_export_rows(conn, keys)
            ]

    @staticmethod
    def _sheet_changed(previous, remote):
        if not remote:
            return False
        return previous is None or (
            remote != previous["confirmed_answer"]
            and remote not in json.loads(previous["attempts"] or "[]")
        )

    async def prepare_answer_exports(self, observations):
        # The worker must commit its intended values before making the request.
        # If Sheets times out after writing, those values are recognizable on replay.
        async with self.get_db(write=True) as conn:
            chosen, state, updates, dirty = {}, [], [], set()
            for row in await self._answer_export_rows(conn, observations):
                key = row["user_id"], row["question_text"]
                original, remote = observations[key]
                if row["name"] != original.name:
                    continue
                local = row["answer_text"]
                if remote == local or self._sheet_changed(row, remote):
                    chosen[key] = remote
                    state.append(
                        (*key, remote, "[]", local if remote != local else None)
                    )
                    if remote != local:
                        updates.append((*key, remote))
                        if row["status"] == "complete":
                            dirty.add(row["user_id"])
                    continue
                attempts = json.loads(row["attempts"] or "[]")
                if local not in attempts:
                    attempts.append(local)
                chosen[key] = local
                state.append((*key, remote, json.dumps(attempts), None))

            await conn.executemany(SET_ANSWER, updates)
            await conn.executemany(SAVE_SHEET_STATE, state)
            if dirty:
                await self._invalidate_match_users(conn, dirty)
                await self._enqueue(
                    conn, "sync_matches", delay=config.SYNC_COALESCE_INTERVAL
                )
            return chosen

    async def confirm_answer_exports(self, written):
        async with self.get_db(write=True) as conn:
            # A user can be deleted while the API request is in flight.
            # UPDATE preserves that deletion if the corresponding state row is gone.
            await conn.executemany(
                """
                UPDATE answer_sheet_state SET confirmed_answer = ?, attempts = '[]'
                WHERE user_id = ? AND question_text = ?
            """,
                [(answer, *key) for key, answer in written.items()],
            )

    async def recover_jobs(self):
        async with self.get_db(write=True) as conn:
            await conn.execute(
                "UPDATE sync_jobs SET status = 'pending' WHERE status = 'processing'"
            )

    async def claim_jobs(self, now, limit=100):
        async with self.get_db(write=True) as conn:
            ready = await conn.execute_fetchall(
                """
                SELECT j.* FROM sync_jobs j
                WHERE j.status = 'pending' AND j.available_at <= ?
                AND (
                    j.job_type NOT IN ('delete_user', 'sync_answer') OR NOT EXISTS (
                        SELECT 1 FROM sync_jobs earlier WHERE earlier.id < j.id
                        AND earlier.job_type IN ('delete_user', 'sync_answer')
                        AND earlier.status IN ('pending', 'processing')
                        AND (earlier.job_type != j.job_type OR earlier.available_at > ? OR earlier.status = 'processing')
                        AND json_extract(earlier.payload, '$.user_id') = json_extract(j.payload, '$.user_id')
                    )
                )
                ORDER BY j.id LIMIT ?
            """,
                (now, now, limit),
            )
            if not ready:
                return []
            kind = ready[0]["job_type"]
            if kind in ("sync_roster", "sync_matches"):
                # The oldest due job opens the window. Include changes that arrived
                # just before the worker woke up without skipping retry delays.
                ready = await conn.execute_fetchall(
                    """SELECT * FROM sync_jobs WHERE status = 'pending' AND job_type = ?
                       AND (attempts = 0 OR available_at <= ?) ORDER BY id LIMIT 1000""",
                    (kind, now),
                )
            # The first eligible job chooses the group. New changes retain their own IDs.
            jobs = [
                Job(row["id"], kind, json.loads(row["payload"]), row["attempts"])
                for row in ready
                if row["job_type"] == kind
            ]
            await conn.executemany(
                "UPDATE sync_jobs SET status = 'processing' WHERE id = ?",
                [(j.id,) for j in jobs],
            )
            return jobs

    async def finish_jobs(self, jobs):
        async with self.get_db(write=True) as conn:
            await conn.executemany(
                "DELETE FROM sync_jobs WHERE id = ?", [(j.id,) for j in jobs]
            )

    async def reschedule_jobs(self, updates):
        async with self.get_db(write=True) as conn:
            await conn.executemany(
                """
                UPDATE sync_jobs SET status = ?, attempts = ?, available_at = ?, last_error = ? WHERE id = ?
            """,
                updates,
            )

    async def retry_failed_jobs(self):
        async with self.get_db(write=True) as conn:
            rows = await conn.execute_fetchall(
                "SELECT id FROM sync_jobs WHERE status = 'failed'"
            )
            await conn.execute(
                "UPDATE sync_jobs SET status = 'pending', attempts = 0, available_at = ?, last_error = NULL WHERE status = 'failed'",
                (time.time(),),
            )
            return [row[0] for row in rows]

    async def job_statuses(self, ids):
        placeholders = ", ".join("?" for _ in ids)
        async with self.get_db() as conn:
            return dict(
                await conn.execute_fetchall(
                    f"SELECT id, status FROM sync_jobs WHERE id IN ({placeholders})",
                    ids,
                )
            )


database = Database(config.DB_FILE)
