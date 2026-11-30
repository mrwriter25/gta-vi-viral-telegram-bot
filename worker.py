"""Render Background Worker entrypoint for GtaViNewsBot.

Runs Telegram long polling only; no HTTP server or Render PORT binding.
The existing bot handlers/video pipeline are imported from bot.py.
"""
import asyncio
import logging
import os

from aiogram import Bot, Dispatcher
from dotenv import load_dotenv

from bot import router, get_rockstar_clip_cache

load_dotenv()
logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s %(levelname)s %(message)s",
)
TOKEN = os.getenv("TELEGRAM_BOT_TOKEN", "").strip()


async def main():
    if not TOKEN:
        raise RuntimeError("TELEGRAM_BOT_TOKEN saknas i Render Environment")

    bot = Bot(TOKEN)
    dispatcher = Dispatcher()
    dispatcher.include_router(router)

    # Warm media cache outside the command's critical path.
    asyncio.create_task(asyncio.to_thread(get_rockstar_clip_cache))

    retry_delay = 5
    try:
        # Keep queued updates; do not discard user messages on restart.
        await bot.delete_webhook(drop_pending_updates=False)
        while True:
            try:
                logging.info("GtaViNewsBot Background Worker: starting Telegram long polling")
                await dispatcher.start_polling(
                    bot,
                    polling_timeout=30,
                    close_bot_session=False,
                )
                logging.warning(
                    "Telegram polling stopped; restarting in %s seconds",
                    retry_delay,
                )
            except asyncio.CancelledError:
                raise
            except Exception:
                logging.exception(
                    "Telegram polling error; retrying in %s seconds",
                    retry_delay,
                )
            await asyncio.sleep(retry_delay)
            retry_delay = min(retry_delay * 2, 60)
    finally:
        await bot.session.close()


if __name__ == "__main__":
    asyncio.run(main())
