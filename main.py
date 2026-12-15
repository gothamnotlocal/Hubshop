from __future__ import annotations

import asyncio
from contextlib import asynccontextmanager
import html
import logging
import os

from fastapi import FastAPI, Form, Request
from fastapi.responses import HTMLResponse, RedirectResponse
from hub_shop_admin import init_db, notify_user, rd, router as hub_shop_router, tx

logging.basicConfig(level=logging.INFO, format="%(asctime)s [%(levelname)s] %(message)s")
logger = logging.getLogger("hub_shop")

BOT_TOKEN = os.getenv("BOT_TOKEN", "").strip()


def _resolve_public_url(request: Request) -> str:
    env_url = os.getenv("PUBLIC_URL", "").strip() or os.getenv("RAILWAY_PUBLIC_DOMAIN", "").strip()
    if env_url:
        return env_url if env_url.startswith("http") else f"https://{env_url}"
    scheme = request.headers.get("x-forwarded-proto") or request.url.scheme or "https"
    host = request.headers.get("host", "")
    return f"{scheme}://{host}" if host else ""


async def run_bot_polling() -> None:
    if not BOT_TOKEN:
        logger.warning("BOT_TOKEN is not set; Telegram bot polling is disabled.")
        return
    try:
        from aiogram import Bot, Dispatcher
        from aiogram.filters import CommandStart
        from aiogram.types import InlineKeyboardButton, InlineKeyboardMarkup, Message, WebAppInfo
    except Exception as exc:
        logger.error("Failed to import aiogram: %s", exc)
        return

    bot = Bot(token=BOT_TOKEN)
    dp = Dispatcher()

    @dp.message(CommandStart())
    async def cmd_start(message: Message) -> None:
        if message.from_user:
            with tx() as conn:
                conn.execute(
                    """
                    INSERT INTO users (user_id, username, full_name)
                    VALUES (?, ?, ?)
                    ON CONFLICT(user_id) DO UPDATE SET
                        username = excluded.username,
                        full_name = excluded.full_name
                    """,
                    (
                        message.from_user.id,
                        message.from_user.username or "",
                        message.from_user.full_name or "",
                    ),
                )

        base_url = (
            os.getenv("PUBLIC_URL", "").strip()
            or os.getenv("RAILWAY_PUBLIC_DOMAIN", "").strip()
        )
        reply_markup = None
        if base_url:
            clean_base = base_url if base_url.startswith("http") else f"https://{base_url}"
            shop_url = f"{clean_base.rstrip('/')}/shop"
            reply_markup = InlineKeyboardMarkup(
                inline_keyboard=[
                    [InlineKeyboardButton(text="Открыть Hub Shop", web_app=WebAppInfo(url=shop_url))]
                ]
            )

        await message.answer(
            "Hub Shop (18+) запущен.\nНажмите кнопку ниже, чтобы открыть каталог жидкостей и устройств.",
            reply_markup=reply_markup,
        )

    logger.info("Starting Telegram bot polling...")
    try:
        await dp.start_polling(bot, handle_signals=False)
    except asyncio.CancelledError:
        logger.info("Telegram bot polling stopped.")
    except Exception as exc:
        logger.error("Telegram bot polling crashed: %s", exc)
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


@app.get("/")
def root(request: Request) -> RedirectResponse:
    base = _resolve_public_url(request)
    target = f"{base}/shop" if base else "/shop"
    return RedirectResponse(url=target)


@app.get("/health")
def health() -> dict:
    return {
        "ok": True,
        "db": os.getenv("HUB_SHOP_DB", "hub_shop.db"),
        "bot_enabled": bool(BOT_TOKEN),
    }


@app.get("/shop", response_class=HTMLResponse)
def shop_page(msg: str = "") -> HTMLResponse:
    init_db()
    with rd() as conn:
        products = conn.execute(
            "SELECT * FROM products WHERE is_active=1 AND stock > 0 ORDER BY id DESC"
        ).fetchall()
        cfg = {r["key"]: r["value"] for r in conn.execute("SELECT key, value FROM settings").fetchall()}

    rows = []
    for p in products:
        title_e = html.escape(str(p["title"]))
        var_e = html.escape(str(p["variant"] or ""))
        kind_e = html.escape(str(p["kind"]))
        rows.append(
            f"""
            <div class="item">
              <div><b>{title_e}</b> <span class="muted">[{kind_e}]</span></div>
              <div class="muted">{var_e} · В наличии: {p['stock']} шт.</div>
              <form method="post" action="/shop/order" class="row" style="margin-top:8px">
                <input type="hidden" name="product_id" value="{p['id']}">
                <input type="number" name="user_id" placeholder="Ваш Telegram ID" required style="width:140px">
                <input type="number" name="qty" value="1" min="1" max="{p['stock']}" style="width:65px">
                <select name="delivery_type">
                  <option value="pickup">Самовывоз</option>
                  <option value="delivery">Доставка</option>
                </select>
                <button type="submit">Заказать · {p['price']}</button>
              </form>
            </div>
            """
        )

    notice = f'<div class="ok">{html.escape(msg)}</div>' if msg else ""
    contact = html.escape(cfg.get("manager_contact", "@manager"))
    note = html.escape(cfg.get("shop_note", ""))

    return HTMLResponse(
        f"""<!doctype html>
<html lang="ru">
<head>
  <meta charset="utf-8">
  <meta name="viewport" content="width=device-width, initial-scale=1">
  <title>Hub Shop</title>
  <style>
    body {{ font-family: system-ui, sans-serif; margin: 0; background: #0f1115; color: #e6e8ee; }}
    .wrap {{ max-width: 760px; margin: 0 auto; padding: 16px; }}
    .item {{ background: #171a21; border: 1px solid #262b36; border-radius: 10px; padding: 12px; margin-bottom: 10px; }}
    .row {{ display: flex; flex-wrap: wrap; gap: 8px; align-items: center; }}
    input, select, button {{ background: #0f1115; color: #fff; border: 1px solid #303746; border-radius: 7px; padding: 7px 10px; }}
    button {{ background: #2563eb; border-color: #2563eb; font-weight: 600; cursor: pointer; }}
    .muted {{ color: #9aa2b2; font-size: 12px; }}
    .ok {{ background: #173326; border: 1px solid #2b6e4e; color: #b7f0d2; padding: 10px; border-radius: 8px; margin-bottom: 12px; }}
  </style>
</head>
<body>
  <div class="wrap">
    <h1>Hub Shop (18+)</h1>
    <div class="muted">{note} · Менеджер: {contact}</div>
    <br>
    {notice}
    {''.join(rows) or '<div class="item">Товаров в наличии пока нет. Добавьте позиции в /admin.</div>'}
  </div>
</body>
</html>
"""
    )


@app.post("/shop/order")
def create_order(
    product_id: int = Form(...),
    user_id: int = Form(...),
    qty: int = Form(1),
    delivery_type: str = Form("pickup"),
) -> RedirectResponse:
    qty = max(1, qty)
    delivery = delivery_type if delivery_type in {"pickup", "delivery"} else "pickup"
    with tx() as conn:
        prod = conn.execute("SELECT * FROM products WHERE id=? AND is_active=1", (product_id,)).fetchone()
        if not prod or int(prod["stock"]) < qty:
            return RedirectResponse(url="/shop?msg=Недостаточно+товара+в+наличии", status_code=303)
        total_price = int(prod["price"]) * qty
        new_stock = int(prod["stock"]) - qty
        conn.execute("UPDATE products SET stock=? WHERE id=?", (new_stock, product_id))
        cur = conn.execute(
            """
            INSERT INTO orders (user_id, product_id, item_title, variant, qty, total_price, delivery_type, status)
            VALUES (?, ?, ?, ?, ?, ?, ?, 'new')
            """,
            (user_id, product_id, prod["title"], prod["variant"], qty, total_price, delivery),
        )
        order_id = cur.lastrowid

    notify_user(user_id, f"Заказ #{order_id} оформлен: {prod['title']} ({prod['variant']}) × {qty} = {total_price}.")
    return RedirectResponse(url=f"/shop?msg=Заказ+%23{order_id}+создан", status_code=303)
