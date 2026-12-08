import copy
import re
import tempfile
import unittest
from pathlib import Path

import requests

from database import AnswerExport, Database, Question
from google_sheets import (
    PERSONAL_HEADER,
    QUESTION_HEADER,
    ROSTER,
    SUMMARY,
    GoogleSheets,
    batches,
)
from google_sheets import _json_size as size
from sync_worker import SyncWorker


class FakeSheets:
    def __init__(self):
        self.books = {"A": {}, "B": {}, "C": {}}
        self.calls = []
        self.timeout_after = None
        self.before_replace = None

    def tab(self, book, title, values, rows=100, columns=10):
        sheet_id = max(self.books[book], default=0) + 1
        self.books[book][sheet_id] = [title, rows, columns, values]
        return sheet_id

    def values(self, book, title):
        return next(tab[3] for tab in self.books[book].values() if tab[0] == title)

    @staticmethod
    def _trim(values):
        rows = [list(row) for row in values]
        for row in rows:
            while row and row[-1] == "":
                row.pop()
        while rows and not rows[-1]:
            rows.pop()
        return rows

    def _read(self, book, a1):
        title, _, cells = a1.rpartition("!")
        title = (title or cells).strip("'").replace("''", "'")
        rows = self.values(book, title)
        if "!" in a1:
            stop = re.search(r"\d+$", cells)
            if stop:
                rows = rows[: int(stop[0])]
            width = 1 if cells == "A:A" else 3
            rows = [row[:width] for row in rows]
        return {"values": self._trim(rows)}

    async def call(self, method, book, *args, **kwargs):
        self.calls.append((method, book, copy.deepcopy(args), copy.deepcopy(kwargs)))
        tabs = self.books[book]
        if method == "fetch_sheet_metadata":
            return {
                "sheets": [
                    {
                        "properties": {
                            "sheetId": sid,
                            "title": tab[0],
                            "index": idx,
                            "gridProperties": {
                                "rowCount": tab[1],
                                "columnCount": tab[2],
                            },
                        }
                    }
                    for idx, (sid, tab) in enumerate(tabs.items())
                ]
            }
        if method == "values_get":
            return self._read(book, args[0])
        if method == "values_batch_get":
            return {"valueRanges": [self._read(book, a1) for a1 in args[0]]}
        body = kwargs["body"]
        if method == "values_batch_update":
            for item in body["data"]:
                title = item["range"].split("!")[0].strip("'")
                self.values(book, title)[:2] = copy.deepcopy(item["values"])
        elif method == "values_batch_clear":
            for a1 in body["ranges"]:
                title, bounds = a1.rsplit("!", 1)
                row = int(re.search(r"\d+", bounds)[0]) - 1
                self.values(book, title.strip("'"))[row][:3] = ["", "", ""]
        elif method == "batch_update":
            replies = []
            for request in body["requests"]:
                kind, item = next(iter(request.items()))
                reply = {}
                replies.append(reply)
                if kind == "addSheet":
                    props = item["properties"]
                    self.assert_unique(tabs, props["title"])
                    grid = props["gridProperties"]
                    tabs[props["sheetId"]] = [
                        props["title"],
                        grid["rowCount"],
                        grid["columnCount"],
                        [],
                    ]
                elif kind == "updateSheetProperties":
                    props = item["properties"]
                    tab = tabs[props["sheetId"]]
                    if "title" in props:
                        self.assert_unique(tabs, props["title"])
                        tab[0] = props["title"]
                    else:
                        grid = props["gridProperties"]
                        tab[1:3] = [grid["rowCount"], grid["columnCount"]]
                elif kind == "deleteSheet":
                    del tabs[item["sheetId"]]
                elif kind == "deleteDimension":
                    target = item["range"]
                    tab = tabs[target["sheetId"]]
                    start, end = target["startIndex"], target["endIndex"]
                    del tab[3][start:end]
                    tab[1] -= end - start
                elif kind == "updateCells":
                    self._update(tabs, item)
                elif kind == "findReplace":
                    target = item["range"]
                    row = tabs[target["sheetId"]][3][target["startRowIndex"]]
                    if self.before_replace:
                        row[2] = self.before_replace
                        self.before_replace = None
                    if row[2] == item["find"]:
                        row[2] = item["replacement"]
                        reply["findReplace"] = {"occurrencesChanged": 1}
            if self.timeout_after and any(
                self.timeout_after in request for request in body["requests"]
            ):
                self.timeout_after = None
                raise requests.ReadTimeout("fake ambiguous response with personal data")
            return {"replies": replies}
        else:
            raise AssertionError(method)
        return {}

    @staticmethod
    def assert_unique(tabs, title):
        assert title not in {tab[0] for tab in tabs.values()}, title

    @staticmethod
    def _update(tabs, item):
        target = item["range"]
        tab = tabs[target["sheetId"]]
        values = tab[3]
        start, end = target.get("startRowIndex", 0), target.get("endRowIndex", tab[1])
        width = target.get("endColumnIndex", tab[2])
        rows = [
            [
                next(iter(cell.get("userEnteredValue", {"blank": ""}).values()))
                for cell in row["values"]
            ]
            for row in item["rows"]
        ]
        assert start + len(rows) <= end <= tab[1] and width <= tab[2]
        while len(values) < start + len(rows):
            values.append([])
        for idx in range(start, min(end, len(values))):
            old = values[idx]
            row = rows[idx - start] if idx - start < len(rows) else []
            values[idx] = row + [""] * (width - len(row)) + old[width:]
        while values and not any(value != "" for value in values[-1]):
            values.pop()


class GoogleSheetsTest(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.fake = FakeSheets()
        self.sheets = GoogleSheets(
            spreadsheet_a="A", spreadsheet_b="B", spreadsheet_c="C", call=self.fake.call
        )

    async def test_upsert_retries_after_commit_and_removes_duplicate_name_rows(self):
        self.fake.tab(
            "B",
            "Вопрос 1",
            [
                ["Q"],
                QUESTION_HEADER,
                ["Name", "oldUser", "old"],
                ["Name", "", "old"],
                ["Other", "", "different"],
            ],
        )
        self.fake.timeout_after = "updateCells"
        q = Question("Q", ("new",), True)
        exports = [
            AnswerExport(1, "Q", "Name", "newUser"),
            AnswerExport(2, "Q", "Third", None),
        ]

        async def reconcile(observations):
            return {key: "new" for key in observations}

        with self.assertRaises(requests.ReadTimeout):
            await self.sheets.upsert_answers([q], exports, reconcile=reconcile)
        await self.sheets.upsert_answers([q], exports, reconcile=reconcile)
        data = [row for row in self.fake.values("B", "Вопрос 1")[2:] if row and row[0]]
        self.assertEqual(
            data,
            [
                ["Name", "newUser", "new"],
                ["Other", "", "different"],
                ["Third", "", "new"],
            ],
        )
        self.assertEqual(
            sum(call[0] == "values_batch_get" for call in self.fake.calls), 2
        )

    async def test_import_reads_in_question_order_and_reorders_tabs_by_header(self):
        self.fake.tab("B", "Вопрос 1", [["First"], QUESTION_HEADER, ["A", "", "a"]])
        second = self.fake.tab(
            "B", "Вопрос 2", [["Second"], QUESTION_HEADER, [], ["B", "", "b"]]
        )
        self.fake.tab("B", "Вопрос 3", [["Removed"], QUESTION_HEADER])
        result = await self.sheets.sync_answers(
            [{"text": "Second"}, {"text": "First"}, {"text": "Missing"}]
        )
        self.assertEqual(
            [(row["question_text"], row["answer_text"]) for row in result],
            [("Second", "b"), ("First", "a")],
        )
        self.assertEqual(
            sum(call[0] == "values_batch_get" for call in self.fake.calls), 1
        )
        await self.sheets.ensure_question_sheets(
            [Question("Second", (), True), Question("First", (), False)]
        )
        self.assertEqual(self.fake.books["B"][second][0], "Вопрос 1")
        self.assertEqual(self.fake.values("B", "Вопрос 2")[-1], ["A", "", "a"])
        self.assertEqual(len(self.fake.books["B"]), 2)

    async def test_repair_interrupted_reorder(self):
        first = self.fake.tab(
            "B", "Вопрос 1", [["First"], QUESTION_HEADER, ["A", "", "a"]]
        )
        self.fake.tab("B", "Вопрос 2", [["Second"], QUESTION_HEADER, ["B", "", "b"]])
        self.fake.timeout_after = "updateSheetProperties"
        questions = [Question("Second", (), True), Question("First", (), False)]
        with self.assertRaises(requests.ReadTimeout):
            await self.sheets.ensure_question_sheets(questions)
        await self.sheets.ensure_question_sheets(questions)
        self.assertEqual(self.fake.books["B"][first][0], "Вопрос 2")
        self.assertEqual(self.fake.values("B", "Вопрос 1")[-1], ["B", "", "b"])

    async def test_match_results_batch_format_once_and_clear_stale_rows(self):
        self.fake.tab("C", SUMMARY, [["old"]] * 10, rows=100, columns=10)
        tables = {
            SUMMARY: [["header"]],
            **{f"Топ {n}": [PERSONAL_HEADER, ["sample", 1, "1"]] for n in range(20)},
        }
        await self.sheets.publish_matches(tables)
        self.assertEqual(len(self.fake.values("C", SUMMARY)), 1)
        self.assertEqual(sum(call[0] == "batch_update" for call in self.fake.calls), 2)
        self.fake.calls.clear()
        tables["Топ 0"] = [PERSONAL_HEADER]
        await self.sheets.publish_matches(tables)
        self.assertEqual(len(self.fake.values("C", "Топ 0")), 1)
        self.assertEqual([call[0] for call in self.fake.calls], ["batch_update"])

    async def test_delete_uses_unique_name_and_does_not_remove_other_tab_rows(self):
        self.fake.tab(
            "B",
            "Вопрос 1",
            [
                ["Q"],
                QUESTION_HEADER,
                ["Name", "", "1"],
                ["Other", "", "2"],
                ["Name", "u", "3"],
            ],
        )
        self.fake.tab("C", SUMMARY, [["header"]])
        self.fake.tab("C", "Топ Name", [PERSONAL_HEADER])
        await self.sheets.clear_users_from_sheets([{"user_id": 1, "name": "Name"}], [])
        self.assertEqual(self.fake.values("B", "Вопрос 1")[-1], ["Other", "", "2"])
        self.assertEqual(len(self.fake.books["C"]), 1)

    async def test_roster_resize_and_split_large_result(self):
        self.fake.tab("B", ROSTER, [["old"]], rows=2, columns=2)
        users = [
            {
                "user_id": i,
                "name": "Имя",
                "username": None,
                "gender": "male",
                "looking_for": "all",
                "status": "complete",
            }
            for i in range(5)
        ]
        await self.sheets.update_user_roster(users)
        self.assertEqual(len(self.fake.values("B", ROSTER)), 6)
        self.sheets.max_bytes = 700
        self.fake.tab("C", SUMMARY, [["old"]] * 60, rows=100)
        table = [[f"ответ {i}" * 4] for i in range(50)]
        await self.sheets.publish_matches({SUMMARY: table})
        self.assertEqual(
            [row[0] for row in self.fake.values("C", SUMMARY)],
            [row[0] for row in table],
        )
        self.assertTrue(
            all(
                size(call[3]["body"]) <= 700
                for call in self.fake.calls
                if call[1] == "C" and call[0] == "batch_update"
            )
        )

    def test_batch_byte_and_operation_limits(self):
        units = [[{"name": "Имя" * 10}]] * 9
        bodies = list(batches(units, "requests", 450, 3))
        self.assertEqual(sum(len(body["requests"]) for body in bodies), 9)
        self.assertTrue(
            all(size(body) <= 450 and len(body["requests"]) <= 3 for body in bodies)
        )


class AnswerConflictTest(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.db = Database(Path(directory.name) / "matchmaking.db")
        await self.db.open()
        self.addAsyncCleanup(self.db.close)
        self.fake = FakeSheets()
        self.fake.tab(
            "A",
            "Questions",
            [
                ["Question_Text", "Option_1", "Option_2", "Option_3"],
                ["Q", "Old", "Bot", "Newest"],
            ],
        )
        self.fake.tab("B", "Вопрос 1", [["Q"], QUESTION_HEADER, ["Name", "", "Old"]])
        sheets = GoogleSheets(
            spreadsheet_a="A", spreadsheet_b="B", spreadsheet_c="C", call=self.fake.call
        )
        self.worker = SyncWorker(self.db, sheets)
        self.questions = [{"text": "Q", "options": ["Old", "Bot", "Newest"]}]
        await self.db.import_sheets(self.questions, [])
        await self.db.unlock_next_question()
        await self.db.register_user(7, None)
        await self.db.set_name(7, "Name", None)
        await self.db.set_gender(7, "male")
        await self.db.set_looking_for(7, "all")
        await self.db.import_sheets(
            self.questions,
            [{"name": "Name", "question_text": "Q", "answer_text": "Old"}],
        )
        async with self.db.get_db(write=True) as conn:
            await conn.execute("DELETE FROM sync_jobs")
        self.version = (await self.db.question_catalog()).version

    @property
    def sheet_row(self):
        return self.fake.values("B", "Вопрос 1")[2]

    async def save(self, value):
        self.assertTrue(
            await self.db.save_answer_and_enqueue_sync(
                7, "Q", value, catalog_version=self.version
            )
        )

    async def run_answer_jobs_again(self):
        async with self.db.get_db(write=True) as conn:
            await conn.execute(
                "UPDATE sync_jobs SET available_at = 0 WHERE job_type = 'sync_answer'"
            )
        self.assertTrue(await self.worker.run_once())

    async def assert_answers(self, value):
        self.assertEqual(await self.db.get_user_answers(7), {"Q": value})
        self.assertEqual(self.sheet_row[2], value)

    async def test_admin_edit_survives_import_and_queued_export(self):
        await self.save("Bot")
        self.sheet_row[2] = "Admin"
        _, count, _ = await self.worker.import_from_sheets()
        self.assertEqual(count, 1)
        await self.assert_answers("Admin")
        await self.run_answer_jobs_again()
        await self.assert_answers("Admin")
        async with self.db.get_db() as conn:
            rows = await conn.execute_fetchall(
                "SELECT superseded_answer FROM answer_sheet_state"
            )
        self.assertEqual([row[0] for row in rows], ["Bot"])

    async def test_import_does_not_restore_an_unchanged_sheet_copy(self):
        await self.save("Bot")
        _, count, _ = await self.worker.import_from_sheets()
        self.assertEqual(count, 0)
        self.assertEqual(await self.db.get_user_answers(7), {"Q": "Bot"})
        await self.run_answer_jobs_again()
        await self.assert_answers("Bot")

    async def test_admin_edit_between_read_and_write_is_adopted_silently(self):
        await self.save("Bot")
        self.fake.before_replace = "Admin"
        with self.assertNoLogs("sync_worker", level="WARNING"):
            await self.run_answer_jobs_again()
            self.assertEqual(self.sheet_row[2], "Admin")
            await self.run_answer_jobs_again()
        await self.assert_answers("Admin")

    async def test_bot_write_before_timeout_is_not_mistaken_for_admin_edit(self):
        await self.save("Bot")
        self.fake.timeout_after = "findReplace"
        with self.assertLogs("sync_worker", level="WARNING"):
            await self.run_answer_jobs_again()
        self.assertEqual(self.sheet_row[2], "Bot")
        await self.save("Newest")
        await self.run_answer_jobs_again()
        await self.assert_answers("Newest")
