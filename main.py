from __future__ import annotations

import asyncio
from contextlib import asynccontextmanager
import os

from fastapi import FastAPI
from hub_shop_admin import init_db, router as hub_shop_router

BOT_TOKEN = os.getenv("BOT_TOKEN", "").strip()
PUBLIC_URL = os.getenv("RAILWAY_PUBLIC_DOMAIN", "").strip()


async def run_bot_polling() -> None:
    if not BOT_TOKEN:
        return
    try:
        from aiogram import Bot, Dispatcher
        from aiogram.filters import CommandStart
        from aiogram.types import InlineKeyboardButton, InlineKeyboardMarkup, Message, WebAppInfo
    except ImportError:
        return

    bot = Bot(token=BOT_TOKEN)
    dp = Dispatcher()

    @dp.message(CommandStart())
    async def cmd_start(message: Message) -> None:
        kb = None
        if PUBLIC_URL:
            base = PUBLIC_URL if PUBLIC_URL.startswith("http") else f"https://{PUBLIC_URL}"
            kb = InlineKeyboardMarkup(
                inline_keyboard=[
                    [InlineKeyboardButton(text="Открыть Hub Shop", web_app=WebAppInfo(url=f"{base}/admin"))]
                ]
            )
        await message.answer(
            "Добро пожаловать в Hub Shop (18+). Жидкости, POD-системы и расходники.",
            reply_markup=kb,
        )

    try:
        await dp.start_polling(bot, handle_signals=False)
    except asyncio.CancelledError:
        pass
    finally:
        await bot.session.close()


@asynccontextmanager
async def lifespan(_: FastAPI):
    init_db()
    bot_task = asyncio.create_task(run_bot_polling()) if BOT_TOKEN else None
    try:
        yield
    finally:
        if bot_task:
            bot_task.cancel()
            await asyncio.gather(bot_task, return_exceptions=True)


app = FastAPI(title="Hub Shop", lifespan=lifespan)
app.include_router(hub_shop_router)


@app.get("/health")
def health() -> dict:
    return {"ok": True, "db": os.getenv("HUB_SHOP_DB", "hub_shop.db")}
