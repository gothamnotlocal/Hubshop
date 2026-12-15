from __future__ import annotations

import asyncio
from contextlib import asynccontextmanager
import html
import logging
import os
from pathlib import Path
from typing import Any
from urllib.parse import quote

from fastapi import FastAPI, Form, HTTPException, Request, status
from fastapi.responses import HTMLResponse, JSONResponse, RedirectResponse
from hub_shop_admin import (
    ADMIN_TG_ID,
    add_category_record,
    add_product_record,
    init_db,
    is_tg_admin_user_id,
    notify_manager,
    notify_user,
    rd,
    resolve_webapp_admin,
    router as hub_shop_router,
    tx,
    verify_telegram_webapp_user,
)

logging.basicConfig(level=logging.INFO, format="%(asctime)s [%(levelname)s] %(message)s")
logger = logging.getLogger("hub_shop")

BOT_TOKEN = os.getenv("BOT_TOKEN", "").strip()
WEBAPP_HTML_PATH = Path(__file__).with_name("webapp.html")


def _resolve_public_url(request: Request) -> str:
    env_url = os.getenv("PUBLIC_URL", "").strip() or os.getenv("RAILWAY_PUBLIC_DOMAIN", "").strip()
    if env_url:
        return env_url if env_url.startswith("http") else f"https://{env_url}"
    scheme = request.headers.get("x-forwarded-proto") or request.url.scheme or "https"
    host = request.headers.get("host", "")
    return f"{scheme}://{host}" if host else ""


def _build_shop_url() -> str:
    base_url = (
        os.getenv("PUBLIC_URL", "").strip()
        or os.getenv("RAILWAY_PUBLIC_DOMAIN", "").strip()
        or "hubshop-production.up.railway.app"
    )
    clean_base = base_url if base_url.startswith("http") else f"https://{base_url}"
    return f"{clean_base.rstrip('/')}/shop"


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

    @dp.message(CommandStart())
    @dp.message(Command("catalog"))
    async def cmd_catalog(message: Message) -> None:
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

        shop_url = _build_shop_url()
        reply_markup = InlineKeyboardMarkup(
            inline_keyboard=[
                [InlineKeyboardButton(text="Открыть каталог HUB SHOP", web_app=WebAppInfo(url=shop_url))]
            ]
        )
        await message.answer(
            "Каталог HUB SHOP — выберите категорию и товары внутри витрины.",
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


app = FastAPI(title="HUB SHOP", lifespan=lifespan)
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


@app.get("/api/catalog")
def api_catalog(request: Request) -> JSONResponse:
    init_db()
    init_data = request.headers.get("x-init-data", "")
    tg_user = verify_telegram_webapp_user(init_data)
    uid = int(tg_user["id"]) if tg_user and tg_user.get("id") is not None else 0
    is_admin = is_tg_admin_user_id(uid)

    with rd() as conn:
        categories = [
            dict(r)
            for r in conn.execute(
                "SELECT id, name, icon, sort_order FROM categories WHERE is_active=1 ORDER BY sort_order, id"
            ).fetchall()
        ]
        products = [
            dict(r)
            for r in conn.execute(
                """
                SELECT p.id, p.category_id, c.name AS category_name, c.icon AS category_icon,
                       p.title, p.description, p.kind, p.variant, p.icon, p.badge,
                       p.image_url, p.old_price, p.price, p.stock
                FROM products p
                LEFT JOIN categories c ON c.id = p.category_id
                WHERE p.is_active=1
                ORDER BY p.id DESC
                """
            ).fetchall()
        ]
        cfg = {r["key"]: r["value"] for r in conn.execute("SELECT key, value FROM settings").fetchall()}

    return JSONResponse(
        {
            "categories": categories,
            "products": products,
            "is_admin": is_admin,
            "manager_contact": cfg.get("manager_contact", "@manager"),
            "shop_note": cfg.get("shop_note", ""),
        }
    )


def _extract_user_meta(request: Request, payload: dict[str, Any] | None = None) -> tuple[int, str, str]:
    init_data = request.headers.get("x-init-data", "")
    if not init_data and payload:
        init_data = str(payload.get("init_data") or "")
    tg_user = verify_telegram_webapp_user(init_data)
    if tg_user and tg_user.get("id") is not None:
        uid = int(tg_user["id"])
        uname = str(tg_user.get("username") or "")
        first = str(tg_user.get("first_name") or "")
        last = str(tg_user.get("last_name") or "")
        full_name = f"{first} {last}".strip()
        return uid, uname, full_name

    raw_uid = 0
    if payload and payload.get("user_id"):
        try:
            raw_uid = int(payload["user_id"])
        except Exception:
            raw_uid = 0
    if not raw_uid:
        header_uid = request.headers.get("x-tg-user-id", "").strip()
        if header_uid.isdigit():
            raw_uid = int(header_uid)
    return raw_uid, "", ""


@app.post("/api/order")
async def api_create_order(request: Request) -> JSONResponse:
    init_db()
    try:
        data = await request.json()
    except Exception:
        raise HTTPException(status_code=400, detail="Invalid JSON")

    items = data.get("items") or []
    note = str(data.get("note") or "").strip()
    delivery_type = "delivery" if data.get("delivery_type") == "delivery" else "pickup"
    uid, uname, full_name = _extract_user_meta(request, data)

    if not items or not isinstance(items, list):
        raise HTTPException(status_code=400, detail="Empty items")

    created_orders: list[dict[str, Any]] = []
    with tx() as conn:
        for raw_item in items:
            pid = int(raw_item.get("id") or 0)
            qty = max(1, int(raw_item.get("qty") or 1))
            prod = conn.execute(
                """
                SELECT p.*, c.name AS cat_name
                FROM products p
                LEFT JOIN categories c ON c.id = p.category_id
                WHERE p.id=? AND p.is_active=1
                """,
                (pid,),
            ).fetchone()
            if not prod:
                raise HTTPException(status_code=404, detail=f"Product {pid} not found")
            if int(prod["stock"]) < qty:
                raise HTTPException(status_code=400, detail=f"Not enough stock for {prod['title']}")

            new_stock = int(prod["stock"]) - qty
            total_price = int(prod["price"]) * qty
            cat_name = str(prod["cat_name"] or "Каталог")

            conn.execute("UPDATE products SET stock=? WHERE id=?", (new_stock, pid))
            cur = conn.execute(
                """
                INSERT INTO orders (
                    user_id, username, full_name, category_name,
                    product_id, item_title, variant, qty, total_price, delivery_type, status, note
                )
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 'new', ?)
                """,
                (
                    uid,
                    uname,
                    full_name,
                    cat_name,
                    pid,
                    str(prod["title"]),
                    str(prod["variant"] or ""),
                    qty,
                    total_price,
                    delivery_type,
                    note,
                ),
            )
            created_orders.append(
                {
                    "order_id": cur.lastrowid,
                    "title": str(prod["title"]),
                    "variant": str(prod["variant"] or ""),
                    "category_name": cat_name,
                    "qty": qty,
                    "total_price": total_price,
                }
            )

    who = f"@{uname}" if uname else (full_name or (f"ID {uid}" if uid else "Покупатель"))
    lines_mgr = [
        "🛒 <b>Новый заказ в HUB SHOP</b>",
        f"Заказчик: <b>{html.escape(who)}</b>" + (f" (<code>{uid}</code>)" if uid else ""),
        f"Получение: <b>{'Доставка' if delivery_type == 'delivery' else 'Самовывоз'}</b>",
        "",
        "<b>Выбранные товары:</b>",
    ]
    total_all = 0
    for item in created_orders:
        total_all += int(item["total_price"])
        var_str = f" ({html.escape(item['variant'])})" if item["variant"] else ""
        lines_mgr.append(
            f"• <b>{html.escape(item['title'])}</b>{var_str} — <b>{item['qty']} шт.</b> "
            f"[{html.escape(item['category_name'])}] · {item['total_price']}"
        )
    lines_mgr.append(f"\nИтого: <b>{total_all}</b>")
    if note:
        lines_mgr.append(f"Комментарий: {html.escape(note)}")
    if uid:
        lines_mgr.append(f"<a href='tg://user?id={uid}'>Написать заказчику</a>")

    notify_manager("\n".join(lines_mgr))

    if uid:
        titles_user = ", ".join(
            f"{html.escape(x['title'])} ×{x['qty']}" for x in created_orders
        )
        notify_user(
            uid,
            f"✅ Заказ оформлен!\nТовары: <b>{titles_user}</b>\nСумма: <b>{total_all}</b>\n"
            f"Сообщение с вашим заказом передано менеджеру.",
        )

    return JSONResponse({"ok": True, "orders": created_orders, "total": total_all})


@app.post("/api/admin/category")
async def api_admin_add_category(request: Request) -> JSONResponse:
    init_data = request.headers.get("x-init-data", "")
    uid, _, _ = _extract_user_meta(request, None)
    if resolve_webapp_admin(request, init_data=init_data, tg_id=uid or None) is None:
        raise HTTPException(status_code=403, detail="Admin access denied")
    data = await request.json()
    name = str(data.get("name") or "").strip()
    icon = str(data.get("icon") or "📁").strip()
    sort_order = int(data.get("sort_order") or 10)
    if not add_category_record(name, icon=icon, sort_order=sort_order):
        raise HTTPException(status_code=400, detail="Category name required")
    return JSONResponse({"ok": True})


@app.post("/api/admin/product")
async def api_admin_add_product(request: Request) -> JSONResponse:
    init_data = request.headers.get("x-init-data", "")
    uid, _, _ = _extract_user_meta(request, None)
    if resolve_webapp_admin(request, init_data=init_data, tg_id=uid or None) is None:
        raise HTTPException(status_code=403, detail="Admin access denied")
    data = await request.json()
    added = add_product_record(
        category_id=int(data.get("category_id") or 0),
        kind=str(data.get("kind") or "item"),
        title=str(data.get("title") or ""),
        variant=str(data.get("variant") or ""),
        price=int(data.get("price") or 0),
        old_price=int(data.get("old_price") or 0),
        stock=int(data.get("stock") or 10),
        icon=str(data.get("icon") or "📦"),
        badge=str(data.get("badge") or ""),
        image_url=str(data.get("image_url") or ""),
        description=str(data.get("description") or ""),
    )
    if added <= 0:
        raise HTTPException(status_code=400, detail="Product title required")
    return JSONResponse({"ok": True, "added": added})


@app.get("/shop", response_class=HTMLResponse)
def shop_page(request: Request) -> HTMLResponse:
    init_db()
    if WEBAPP_HTML_PATH.exists():
        return HTMLResponse(content=WEBAPP_HTML_PATH.read_text(encoding="utf-8"))
    return HTMLResponse(content="<h3>webapp.html not found</h3>", status_code=404)


def _require_webapp_admin(request: Request, init_data: str, tg_id: int | None) -> int:
    uid = resolve_webapp_admin(request, init_data=init_data, tg_id=tg_id)
    if uid is None:
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="Admin access denied")
    return uid


@app.post("/shop/admin/category/add")
def webapp_add_category(
    request: Request,
    name: str = Form(...),
    icon: str = Form("📁"),
    sort_order: int = Form(10),
    init_data: str = Form(""),
    tg_id: int | None = Form(None),
) -> RedirectResponse:
    uid = _require_webapp_admin(request, init_data=init_data, tg_id=tg_id)
    ok = add_category_record(name, icon=icon, sort_order=sort_order)
    q_init = quote(init_data)
    q_msg = quote(f"Категория «{name.strip()}» добавлена" if ok else "Укажите название категории")
    return RedirectResponse(url=f"/shop?tg_id={uid}&init_data={q_init}&msg={q_msg}", status_code=303)


@app.post("/shop/admin/product/add")
def webapp_add_product(
    request: Request,
    category_id: int = Form(...),
    kind: str = Form("item"),
    title: str = Form(...),
    variant: str = Form(""),
    price: int = Form(...),
    old_price: int = Form(0),
    stock: int = Form(10),
    icon: str = Form("📦"),
    badge: str = Form(""),
    image_url: str = Form(""),
    description: str = Form(""),
    init_data: str = Form(""),
    tg_id: int | None = Form(None),
) -> RedirectResponse:
    uid = _require_webapp_admin(request, init_data=init_data, tg_id=tg_id)
    added = add_product_record(
        category_id=category_id,
        kind=kind,
        title=title,
        variant=variant,
        price=price,
        old_price=old_price,
        stock=stock,
        icon=icon,
        badge=badge,
        image_url=image_url,
        description=description,
    )
    q_init = quote(init_data)
    q_msg = quote(f"Добавлено товаров: {added}" if added > 0 else "Укажите название товара")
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
