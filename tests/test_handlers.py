import tempfile
import unittest
from pathlib import Path
from unittest.mock import AsyncMock, patch

from aiogram import Bot, Dispatcher
from aiogram.methods import AnswerCallbackQuery, EditMessageText, SendMessage
from aiogram.types import Update

import handlers
from database import Database


class HandlersTest(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.db = Database(Path(directory.name) / "matchmaking.db")
        await self.db.open()
        self.addAsyncCleanup(self.db.close)
        self.addCleanup(patch.stopall)
        patch("handlers.db", self.db).start()
        self.bot = Bot(token="123456:TEST")
        self.addAsyncCleanup(self.bot.session.close)
        self.bot.session = AsyncMock()
        self.worker = AsyncMock()
        self.dispatcher = Dispatcher()
        handlers.router._parent_router = None
        self.dispatcher.include_router(handlers.router)
        self.uid = 7
        self.update_id = 0

    async def feed(self, text, callback=False):
        self.update_id += 1
        user = {"id": self.uid, "is_bot": False, "first_name": "Test"}
        message = {
            "message_id": self.update_id,
            "date": 1750000000,
            "chat": {"id": self.uid, "type": "private"},
            "from": user,
            "text": text,
        }
        fields = {"message": message}
        if callback:
            fields = {
                "callback_query": {
                    "id": str(self.update_id),
                    "from": user,
                    "chat_instance": "chat",
                    "message": {**message, "text": "Question"},
                    "data": text,
                }
            }
        update = Update.model_validate(
            {"update_id": self.update_id, **fields}, context={"bot": self.bot}
        )
        await self.dispatcher.feed_update(self.bot, update, sync_worker=self.worker)
        return [call.args[1] for call in self.bot.session.await_args_list]

    async def prepare_question(self):
        await self.db.import_sheets([{"text": "Question", "options": ["A", "B"]}], [])
        await self.db.unlock_next_question()
        return (await self.db.question_catalog()).version

    async def test_registration_and_answer_ack_have_no_sheets_dependency(self):
        version = await self.prepare_question()
        await self.feed("/start")
        await self.feed("New user")
        await self.feed("gender_male", callback=True)
        methods = await self.feed("looking_all", callback=True)
        question = methods[-1]
        self.assertIsInstance(question, SendMessage)
        self.assertEqual(
            question.reply_markup.inline_keyboard[0][0].callback_data,
            f"ans_0_0_{version}",
        )
        self.bot.session.reset_mock()
        methods = await self.feed(f"ans_0_1_{version}", callback=True)
        self.assertEqual(
            [type(method) for method in methods],
            [AnswerCallbackQuery, EditMessageText, SendMessage],
        )
        self.assertIn("Поздравляем!", methods[-1].text)
        self.assertEqual(await self.db.get_user_answers(self.uid), {"Question": "B"})
        self.assertEqual((await self.db.get_user(self.uid))["status"], "complete")
        self.assertEqual(self.worker.mock_calls, [])

    async def test_rejects_malformed_and_stale_answers(self):
        version = await self.prepare_question()
        await self.feed("/start")
        for value in ("ans_0_-1", "ans_0_99", "ans_nan_1", f"ans_0_0_{version + 1}"):
            self.bot.session.reset_mock()
            methods = await self.feed(value, callback=True)
            self.assertEqual(
                [type(method) for method in methods], [AnswerCallbackQuery]
            )

    async def test_update_dispatches_worker_for_admin_only(self):
        self.worker.import_from_sheets.return_value = (2, 3, (8,))
        self.worker.wait_for.return_value = "done"
        methods = await self.feed("/update")
        self.assertIn("Доступ запрещён", methods[-1].text)
        self.worker.import_from_sheets.assert_not_awaited()
        await self.db.add_admin(self.uid, None)
        methods = await self.feed("/update")
        self.worker.import_from_sheets.assert_awaited_once()
        self.assertIn("2 вопросов и 3 ответов", methods[-1].text)
