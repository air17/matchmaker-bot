import argparse
import asyncio
import logging

from database import database
from google_sheets import GoogleSheets
from sync_worker import SyncWorker, worker_lock


async def update_all_tops(*, retry_failed=False):
    with worker_lock(database.path) as acquired:
        await database.open()
        try:
            jobs = await database.retry_failed_jobs() if retry_failed else []
            jobs.append(await database.force_match_sync())
            if not acquired:
                print("The bot will process the queued match update.")
                return True

            worker = SyncWorker(database, GoogleSheets())
            task = asyncio.create_task(worker.run())
            try:
                status = await worker.wait_for(jobs, timeout=300)
            finally:
                worker.stop()
                await task
            print(
                {
                    "done": "Successfully updated all top matches (Summary and Personal sheets).",
                    "failed": "Google Sheets rejected the update. The job remains in SQLite.",
                    "pending": "The match update remains queued in SQLite.",
                }[status]
            )
            return status == "done"
        finally:
            await database.close()


if __name__ == "__main__":
    logging.basicConfig(level=logging.INFO)
    parser = argparse.ArgumentParser(
        description="Recalculate and publish all match results."
    )
    parser.add_argument(
        "--retry-failed", action="store_true", help="Retry failed Google Sheets jobs."
    )
    args = parser.parse_args()
    raise SystemExit(
        0 if asyncio.run(update_all_tops(retry_failed=args.retry_failed)) else 1
    )
