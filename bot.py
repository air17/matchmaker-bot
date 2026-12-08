import asyncio
import logging

from aiogram import Bot, Dispatcher
from aiogram.fsm.storage.memory import MemoryStorage, SimpleEventIsolation

import config
import handlers
from database import database
from google_sheets import GoogleSheets
from sync_worker import SyncWorker, worker_lock


async def main():
    logging.basicConfig(level=logging.INFO)
    with worker_lock(database.path) as acquired:
        if not acquired:
            raise SystemExit("Another instance is running for this database.")
        await database.open()
        try:
            if config.INITIAL_ADMIN_ID and config.INITIAL_ADMIN_USERNAME:
                await database.add_admin(
                    int(config.INITIAL_ADMIN_ID), config.INITIAL_ADMIN_USERNAME
                )

            async with Bot(token=config.BOT_TOKEN) as bot:
                dp = Dispatcher(
                    storage=MemoryStorage(), events_isolation=SimpleEventIsolation()
                )
                dp.include_router(handlers.router)
                sync_worker = SyncWorker(database, GoogleSheets())
                worker_task = asyncio.create_task(sync_worker.run())
                try:
                    await bot.delete_webhook(drop_pending_updates=False)
                    await dp.start_polling(
                        bot, sync_worker=sync_worker, close_bot_session=False
                    )
                finally:
                    sync_worker.stop()
                    await worker_task
        finally:
            await database.close()


if __name__ == "__main__":
    asyncio.run(main())
