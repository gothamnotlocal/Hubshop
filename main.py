from __future__ import annotations

import asyncio
from contextlib import asynccontextmanager
import html
import logging
import os
from urllib.parse import quote

from fastapi import FastAPI, Form, HTTPException, Request, status
from fastapi.responses import HTMLResponse, RedirectResponse
from hub_shop_admin import (
    ADMIN_TG_ID,
    add_product_record,
    init_db,
    is_tg_admin_user_id,
    notify_user,
    rd,
    resolve_webapp_admin,
    router as hub_shop_router,
    tx,
)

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
        from aiogram.filters import Command, CommandStart
        from aiogram.types import InlineKeyboardButton, InlineKeyboardMarkup, Message, WebAppInfo
    except Exception as exc:
        logger.error("Failed to import aiogram: %s", exc)
        return

    bot = Bot(token=BOT_TOKEN)
    dp = Dispatcher()

    def build_shop_url() -> str:
        base_url = (
            os.getenv("PUBLIC_URL", "").strip()
            or os.getenv("RAILWAY_PUBLIC_DOMAIN", "").strip()
            or "hubshop-production.up.railway.app"
        )
        clean_base = base_url if base_url.startswith("http") else f"https://{base_url}"
        return f"{clean_base.rstrip('/')}/shop"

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

        shop_url = build_shop_url()
        reply_markup = InlineKeyboardMarkup(
            inline_keyboard=[
                [InlineKeyboardButton(text="Открыть Hub Shop", web_app=WebAppInfo(url=shop_url))]
            ]
        )
        await message.answer(
            "Hub Shop (18+) запущен.\nНажмите кнопку ниже, чтобы открыть каталог.",
            reply_markup=reply_markup,
        )

    @dp.message(Command("admin"))
    async def cmd_admin(message: Message) -> None:
        uid = message.from_user.id if message.from_user else 0
        if not is_tg_admin_user_id(uid):
            await message.answer("Доступ запрещён.")
            return
        shop_url = build_shop_url()
        reply_markup = InlineKeyboardMarkup(
            inline_keyboard=[
                [InlineKeyboardButton(text="Открыть Web App админку", web_app=WebAppInfo(url=shop_url))]
            ]
        )
        await message.answer(
            f"Админ-режим активен для ID {uid}. Откройте Web App по кнопке ниже:",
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
        "admin_tg_id_configured": bool(ADMIN_TG_ID),
    }


@app.get("/shop", response_class=HTMLResponse)
def shop_page(
    request: Request,
    msg: str = "",
    init_data: str = "",
    tg_id: int | None = None,
) -> HTMLResponse:
    init_db()
    admin_uid = resolve_webapp_admin(request, init_data=init_data, tg_id=tg_id)
    is_admin = admin_uid is not None

    with rd() as conn:
        products = conn.execute(
            "SELECT * FROM products WHERE is_active=1 AND stock > 0 ORDER BY id DESC"
        ).fetchall()
        categories = conn.execute("SELECT * FROM categories ORDER BY sort_order, id").fetchall()
        cfg = {r["key"]: r["value"] for r in conn.execute("SELECT key, value FROM settings").fetchall()}
        all_products = conn.execute("SELECT * FROM products ORDER BY id DESC").fetchall() if is_admin else []
        recent_orders = conn.execute("SELECT * FROM orders ORDER BY id DESC LIMIT 20").fetchall() if is_admin else []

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
                <input type="number" class="tg-uid-input" name="user_id" placeholder="Ваш Telegram ID" required style="width:145px">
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

    admin_panel_html = ""
    if is_admin:
        cat_opts = "".join(
            f'<option value="{c["id"]}">{html.escape(str(c["name"]))}</option>' for c in categories
        )
        admin_prod_rows = "".join(
            f"""
            <tr>
              <td>#{p['id']}</td>
              <td><b>{html.escape(str(p['title']))}</b> <span class="muted">({html.escape(str(p['variant'] or ''))})</span></td>
              <td>{p['price']}</td>
              <td><b>{p['stock']}</b> шт.</td>
              <td>
                <form method="post" action="/shop/admin/stock" class="row" style="display:inline">
                  <input type="hidden" name="init_data" class="init-data-field" value="{html.escape(init_data)}">
                  <input type="hidden" name="tg_id" value="{admin_uid}">
                  <input type="hidden" name="product_id" value="{p['id']}">
                  <input type="number" name="delta" value="5" style="width:65px">
                  <button type="submit" class="secondary">+/-</button>
                </form>
              </td>
            </tr>
            """
            for p in all_products
        )
        order_list_html = "".join(
            f"<div class='muted'>#{o['id']} · UID {o['user_id']} · {html.escape(str(o['item_title']))} × {o['qty']} · {o['total_price']} · <b>{html.escape(str(o['status']))}</b></div>"
            for o in recent_orders
        ) or "<div class='muted'>Заказов пока нет</div>"

        admin_panel_html = f"""
        <div class="admin-box">
          <h2>Админ-панель (Telegram ID: {admin_uid})</h2>
          <form method="post" action="/shop/admin/product/add" class="row" style="margin-bottom:12px">
            <input type="hidden" name="init_data" class="init-data-field" value="{html.escape(init_data)}">
            <input type="hidden" name="tg_id" value="{admin_uid}">
            <select name="category_id">{cat_opts}</select>
            <select name="kind">
              <option value="liquid">Жидкость</option>
              <option value="pod">POD-система</option>
              <option value="vape">Вейп / Мод</option>
              <option value="coil">Испаритель / Картридж</option>
            </select>
            <input type="text" name="title" placeholder="Название (например, Chaser Lux)" required>
            <input type="text" name="variant" placeholder="Варианты через | : 20mg Мята | 50mg Яблоко">
            <input type="number" name="price" placeholder="Цена" min="0" required style="width:90px">
            <input type="number" name="stock" placeholder="Остаток" value="10" min="0" style="width:85px">
            <button type="submit">Добавить товар</button>
          </form>

          <table>
            <thead>
              <tr><th>ID</th><th>Товар</th><th>Цена</th><th>Сток</th><th>Склад</th></tr>
            </thead>
            <tbody>{admin_prod_rows or '<tr><td colspan="5" class="muted">Товаров нет</td></tr>'}</tbody>
          </table>

          <h3 style="margin:14px 0 6px;font-size:14px;">Последние заказы</h3>
          {order_list_html}
        </div>
        """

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
  <script src="https://telegram.org/js/telegram-web-app.js"></script>
  <style>
    body {{ font-family: system-ui, sans-serif; margin: 0; background: #0f1115; color: #e6e8ee; }}
    .wrap {{ max-width: 820px; margin: 0 auto; padding: 16px; }}
    .item {{ background: #171a21; border: 1px solid #262b36; border-radius: 10px; padding: 12px; margin-bottom: 10px; }}
    .admin-box {{ background: #141923; border: 1px solid #2d436b; border-radius: 10px; padding: 14px; margin-bottom: 16px; }}
    .row {{ display: flex; flex-wrap: wrap; gap: 8px; align-items: center; }}
    input, select, button {{ background: #0f1115; color: #fff; border: 1px solid #303746; border-radius: 7px; padding: 7px 10px; font-size: 13px; }}
    button {{ background: #2563eb; border-color: #2563eb; font-weight: 600; cursor: pointer; }}
    button.secondary {{ background: #232834; border-color: #343c4d; }}
    table {{ width: 100%; border-collapse: collapse; font-size: 13px; }}
    th, td {{ text-align: left; padding: 6px; border-bottom: 1px solid #232834; }}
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
    {admin_panel_html}
    {''.join(rows) or '<div class="item">Товаров в наличии пока нет.</div>'}
  </div>
  <script>
    (function() {{
      const tg = window.Telegram && window.Telegram.WebApp ? window.Telegram.WebApp : null;
      if (!tg) return;
      tg.ready();
      const initData = tg.initData || "";
      const user = tg.initDataUnsafe && tg.initDataUnsafe.user ? tg.initDataUnsafe.user : null;
      if (user && user.id) {{
        document.querySelectorAll(".tg-uid-input").forEach(el => {{
          if (!el.value) el.value = String(user.id);
        }});
      }}
      document.querySelectorAll(".init-data-field").forEach(el => {{
        if (initData) el.value = initData;
      }});
      const params = new URLSearchParams(window.location.search);
      if (initData && !params.get("init_data")) {{
        const nextUrl = new URL(window.location.href);
        nextUrl.searchParams.set("init_data", initData);
        window.location.replace(nextUrl.toString());
      }}
    }})();
  </script>
</body>
</html>
"""
    )


def _require_webapp_admin(request: Request, init_data: str, tg_id: int | None) -> int:
    uid = resolve_webapp_admin(request, init_data=init_data, tg_id=tg_id)
    if uid is None:
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="Admin access denied")
    return uid


@app.post("/shop/admin/product/add")
def webapp_add_product(
    request: Request,
    category_id: int = Form(...),
    kind: str = Form("liquid"),
    title: str = Form(...),
    variant: str = Form(""),
    price: int = Form(...),
    stock: int = Form(0),
    init_data: str = Form(""),
    tg_id: int | None = Form(None),
) -> RedirectResponse:
    uid = _require_webapp_admin(request, init_data=init_data, tg_id=tg_id)
    added = add_product_record(category_id, kind, title, variant, price, stock)
    q_init = quote(init_data)
    q_msg = quote(f"Добавлено позиций: {added}" if added > 0 else "Укажите название товара")
    return RedirectResponse(url=f"/shop?tg_id={uid}&init_data={q_init}&msg={q_msg}", status_code=303)


@app.post("/shop/admin/stock")
def webapp_change_stock(
    request: Request,
    product_id: int = Form(...),
    delta: int = Form(...),
    init_data: str = Form(""),
    tg_id: int | None = Form(None),
) -> RedirectResponse:
    uid = _require_webapp_admin(request, init_data=init_data, tg_id=tg_id)
    with tx() as conn:
        row = conn.execute("SELECT stock FROM products WHERE id=?", (product_id,)).fetchone()
        if row:
            new_stock = max(0, int(row["stock"]) + delta)
            conn.execute("UPDATE products SET stock=? WHERE id=?", (new_stock, product_id))
    q_init = quote(init_data)
    return RedirectResponse(
        url=f"/shop?tg_id={uid}&init_data={q_init}&msg={quote('Остаток обновлён')}",
        status_code=303,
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
