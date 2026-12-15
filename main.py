import asyncio
import hashlib
import hmac
import html
import json
import logging
import os
import secrets
import sqlite3
import time
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any, Optional
from urllib.parse import parse_qsl

from aiogram import Bot, Dispatcher, F, Router
from aiogram.client.default import DefaultBotProperties
from aiogram.enums import ParseMode
from aiogram.filters import Command, CommandStart
from aiogram.types import (
    InlineKeyboardButton,
    InlineKeyboardMarkup,
    LabeledPrice,
    MenuButtonWebApp,
    Message,
    PreCheckoutQuery,
    WebAppInfo,
)
from dotenv import load_dotenv
from fastapi import Depends, FastAPI, Form, Header, HTTPException, Request, status
from fastapi.responses import HTMLResponse, JSONResponse, RedirectResponse
from fastapi.security import HTTPBasic, HTTPBasicCredentials

load_dotenv()

logging.basicConfig(level=logging.INFO, format="%(asctime)s [%(levelname)s] %(message)s")
log = logging.getLogger("hubshop")

BOT_TOKEN = os.getenv("BOT_TOKEN", "").strip()
ADMIN_PASSWORD = os.getenv("ADMIN_PASSWORD", "").strip()
ADMIN_IDS = {
    int(x.strip())
    for x in os.getenv("ADMIN_IDS", "").split(",")
    if x.strip().isdigit()
}
WEBAPP_URL = os.getenv("WEBAPP_URL", "").strip().rstrip("/")
DB_PATH = os.getenv("DB_PATH", "hubshop.sqlite3").strip()
PORT = int(os.getenv("PORT", "8080"))

if not BOT_TOKEN:
    raise RuntimeError("Не задан BOT_TOKEN в переменных окружения")
if not ADMIN_PASSWORD or len(ADMIN_PASSWORD) < 6:
    raise RuntimeError("Не задан надёжный ADMIN_PASSWORD (минимум 6 символов)")

BASE_DIR = Path(__file__).resolve().parent
WEBAPP_FILE = BASE_DIR / "webapp.html"


# -------------------- DATABASE --------------------
def get_conn() -> sqlite3.Connection:
    db_file = Path(DB_PATH)
    if db_file.parent and str(db_file.parent) != ".":
        db_file.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(DB_PATH, timeout=30, isolation_level=None)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA journal_mode=WAL;")
    conn.execute("PRAGMA foreign_keys=ON;")
    return conn


def init_db() -> None:
    conn = get_conn()
    try:
        conn.executescript(
            """
            CREATE TABLE IF NOT EXISTS users (
                user_id INTEGER PRIMARY KEY,
                username TEXT DEFAULT '',
                first_name TEXT DEFAULT '',
                stars INTEGER NOT NULL DEFAULT 0,
                created_at INTEGER NOT NULL
            );

            CREATE TABLE IF NOT EXISTS categories (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                name TEXT NOT NULL,
                icon TEXT NOT NULL DEFAULT '✨',
                sort_order INTEGER NOT NULL DEFAULT 100,
                active INTEGER NOT NULL DEFAULT 1
            );

            CREATE TABLE IF NOT EXISTS products (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                category_id INTEGER NOT NULL,
                title TEXT NOT NULL,
                description TEXT NOT NULL DEFAULT '',
                icon TEXT NOT NULL DEFAULT '💎',
                image_url TEXT NOT NULL DEFAULT '',
                badge TEXT NOT NULL DEFAULT '',
                price INTEGER NOT NULL,
                old_price INTEGER NOT NULL DEFAULT 0,
                delivery_type TEXT NOT NULL DEFAULT 'auto', -- auto | manual
                manual_stock INTEGER NOT NULL DEFAULT 0,
                active INTEGER NOT NULL DEFAULT 1,
                sort_order INTEGER NOT NULL DEFAULT 100,
                FOREIGN KEY (category_id) REFERENCES categories(id) ON DELETE CASCADE
            );

            CREATE TABLE IF NOT EXISTS stock_items (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                product_id INTEGER NOT NULL,
                payload TEXT NOT NULL,
                sold INTEGER NOT NULL DEFAULT 0,
                order_id INTEGER,
                created_at INTEGER NOT NULL,
                FOREIGN KEY (product_id) REFERENCES products(id) ON DELETE CASCADE
            );

            CREATE TABLE IF NOT EXISTS orders (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                user_id INTEGER NOT NULL,
                product_id INTEGER NOT NULL,
                product_title TEXT NOT NULL,
                price INTEGER NOT NULL,
                delivered TEXT NOT NULL DEFAULT '',
                status TEXT NOT NULL DEFAULT 'completed', -- completed | pending | refunded
                charge_id TEXT DEFAULT '',
                created_at INTEGER NOT NULL
            );

            CREATE TABLE IF NOT EXISTS topups (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                user_id INTEGER NOT NULL,
                stars INTEGER NOT NULL,
                charge_id TEXT UNIQUE NOT NULL,
                created_at INTEGER NOT NULL
            );
            """
        )

        # Демо-категория и товар при самом первом запуске пустой БД
        cat_count = conn.execute("SELECT COUNT(*) AS c FROM categories").fetchone()["c"]
        if cat_count == 0:
            now = int(time.time())
            cur = conn.execute(
                "INSERT INTO categories (name, icon, sort_order, active) VALUES (?, ?, ?, 1)",
                ("Популярное", "🔥", 10),
            )
            cat_id = cur.lastrowid
            conn.execute(
                "INSERT INTO categories (name, icon, sort_order, active) VALUES (?, ?, ?, 1)",
                ("Подписки и ключи", "💎", 20),
            )
            p_cur = conn.execute(
                """
                INSERT INTO products
                (category_id, title, description, icon, badge, price, old_price, delivery_type, manual_stock, active, sort_order)
                VALUES (?, ?, ?, ?, ?, ?, ?, 'auto', 0, 1, 10)
                """,
                (
                    cat_id,
                    "HUB VIP Pass (30 дней)",
                    "Мгновенная автовыдача ключа доступа сразу после оплаты в Telegram Stars.",
                    "👑",
                    "ХИТ",
                    50,
                    75,
                ),
            )
            prod_id = p_cur.lastrowid
            conn.execute(
                "INSERT INTO stock_items (product_id, payload, sold, created_at) VALUES (?, ?, 0, ?)",
                (prod_id, "HUB-VIP-DEMO-2026-KEY", now),
            )
    finally:
        conn.close()


def ensure_user(conn: sqlite3.Connection, user_id: int, username: str = "", first_name: str = "") -> dict:
    now = int(time.time())
    row = conn.execute("SELECT * FROM users WHERE user_id = ?", (user_id,)).fetchone()
    if not row:
        conn.execute(
            "INSERT INTO users (user_id, username, first_name, stars, created_at) VALUES (?, ?, ?, 0, ?)",
            (user_id, username or "", first_name or "", now),
        )
        row = conn.execute("SELECT * FROM users WHERE user_id = ?", (user_id,)).fetchone()
    else:
        if (username and row["username"] != username) or (first_name and row["first_name"] != first_name):
            conn.execute(
                "UPDATE users SET username = ?, first_name = ? WHERE user_id = ?",
                (username or row["username"], first_name or row["first_name"], user_id),
            )
            row = conn.execute("SELECT * FROM users WHERE user_id = ?", (user_id,)).fetchone()
    return dict(row)


# -------------------- TELEGRAM INITDATA VERIFICATION --------------------
def verify_init_data(init_data: str) -> dict[str, Any]:
    if not init_data:
        raise HTTPException(status_code=401, detail="Отсутствует X-Init-Data")

    parsed = dict(parse_qsl(init_data, keep_blank_values=True))
    received_hash = parsed.pop("hash", None)
    if not received_hash:
        raise HTTPException(status_code=401, detail="Нет подписи hash")

    data_check_string = "\n".join(f"{k}={v}" for k, v in sorted(parsed.items()))
    secret_key = hmac.new(b"WebAppData", BOT_TOKEN.encode("utf-8"), hashlib.sha256).digest()
    calculated_hash = hmac.new(secret_key, data_check_string.encode("utf-8"), hashlib.sha256).hexdigest()

    if not hmac.compare_digest(calculated_hash, received_hash):
        raise HTTPException(status_code=401, detail="Неверная подпись Telegram WebApp")

    auth_date = int(parsed.get("auth_date", "0") or 0)
    if auth_date and (time.time() - auth_date) > 86400:
        raise HTTPException(status_code=401, detail="Сессия устарела, перезапустите Mini App")

    user_raw = parsed.get("user")
    if not user_raw:
        raise HTTPException(status_code=401, detail="Нет данных пользователя")

    return json.loads(user_raw)


# -------------------- BOT SETUP --------------------
bot = Bot(token=BOT_TOKEN, default=DefaultBotProperties(parse_mode=ParseMode.HTML))
dp = Dispatcher()
router = Router()
dp.include_router(router)


async def notify_admins(text: str) -> None:
    for aid in ADMIN_IDS:
        try:
            await bot.send_message(aid, text)
        except Exception as e:
            log.warning("Не удалось отправить уведомление админу %s: %s", aid, e)


@router.message(CommandStart())
async def cmd_start(message: Message) -> None:
    conn = get_conn()
    try:
        ensure_user(
            conn,
            message.from_user.id,
            message.from_user.username or "",
            message.from_user.first_name or "",
        )
    finally:
        conn.close()

    kb_rows = []
    if WEBAPP_URL.startswith("https://"):
        kb_rows.append(
            [InlineKeyboardButton(text="🛍 Открыть HUB SHOP", web_app=WebAppInfo(url=WEBAPP_URL))]
        )
    kb = InlineKeyboardMarkup(inline_keyboard=kb_rows) if kb_rows else None

    await message.answer(
        "✨ <b>Добро пожаловать в HUB SHOP!</b>\n\n"
        "Цифровые товары, подписки и ключи с мгновенной выдачей за <b>Telegram Stars ⭐</b>.\n"
        "Нажми кнопку ниже, чтобы открыть витрину магазина 👇",
        reply_markup=kb,
    )


@router.message(Command("admin"))
async def cmd_admin(message: Message) -> None:
    if message.from_user.id not in ADMIN_IDS:
        return
    url = f"{WEBAPP_URL}/admin" if WEBAPP_URL else "/admin"
    await message.answer(
        f"🔐 <b>Панель управления HUB SHOP</b>\n\n"
        f"Ссылка: <code>{html.escape(url)}</code>\n"
        f"Логин: <code>admin</code>"
    )


@router.pre_checkout_query()
async def on_pre_checkout(query: PreCheckoutQuery) -> None:
    await query.answer(ok=True)


@router.message(F.successful_payment)
async def on_successful_payment(message: Message) -> None:
    sp = message.successful_payment
    if not sp or sp.currency != "XTR":
        return

    user_id = message.from_user.id
    stars_amount = int(sp.total_amount)
    charge_id = sp.telegram_payment_charge_id
    payload = sp.invoice_payload or ""
    now = int(time.time())

    conn = get_conn()
    try:
        conn.execute("BEGIN IMMEDIATE;")
        ensure_user(
            conn,
            user_id,
            message.from_user.username or "",
            message.from_user.first_name or "",
        )

        # Защита от повторного начисления
        exists = conn.execute("SELECT id FROM topups WHERE charge_id = ?", (charge_id,)).fetchone()
        if exists:
            conn.execute("COMMIT;")
            return

        conn.execute(
            "INSERT INTO topups (user_id, stars, charge_id, created_at) VALUES (?, ?, ?, ?)",
            (user_id, stars_amount, charge_id, now),
        )
        conn.execute("UPDATE users SET stars = stars + ? WHERE user_id = ?", (stars_amount, user_id))
        conn.execute("COMMIT;")
    except Exception:
        conn.execute("ROLLBACK;")
        raise
    finally:
        conn.close()

    await message.answer(
        f"💫 <b>Баланс пополнен на +{stars_amount} ⭐</b>\n"
        f"Теперь вы можете оплачивать любые товары в витрине HUB SHOP!"
    )
    await notify_admins(
        f"💰 <b>Пополнение баланса</b>\n"
        f"Юзер: <code>{user_id}</code> (@{html.escape(message.from_user.username or '-')})\n"
        f"Сумма: <b>+{stars_amount} ⭐</b>\n"
        f"Payload: <code>{html.escape(payload)}</code>"
    )


# -------------------- FASTAPI APP --------------------
@asynccontextmanager
async def lifespan(app: FastAPI):
    init_db()
    if WEBAPP_URL.startswith("https://"):
        try:
            await bot.set_chat_menu_button(
                menu_button=MenuButtonWebApp(
                    text="HUB SHOP",
                    web_app=WebAppInfo(url=WEBAPP_URL),
                )
            )
        except Exception as e:
            log.warning("Не удалось установить MenuButtonWebApp: %s", e)

    polling_task = asyncio.create_task(dp.start_polling(bot, handle_signals=False))
    log.info("HUB SHOP запущен на порту %s", PORT)
    try:
        yield
    finally:
        polling_task.cancel()
        await bot.session.close()


app = FastAPI(title="HUB SHOP", lifespan=lifespan)
security = HTTPBasic()


def check_admin(credentials: HTTPBasicCredentials = Depends(security)) -> str:
    ok_user = secrets.compare_digest(credentials.username.encode("utf-8"), b"admin")
    ok_pass = secrets.compare_digest(
        credentials.password.encode("utf-8"), ADMIN_PASSWORD.encode("utf-8")
    )
    if not (ok_user and ok_pass):
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Неверный логин или пароль",
            headers={"WWW-Authenticate": 'Basic realm="HUB SHOP Admin"'},
        )
    return credentials.username


# -------------------- WEBAPP ROUTES --------------------
@app.get("/", response_class=HTMLResponse)
async def serve_webapp() -> HTMLResponse:
    if not WEBAPP_FILE.exists():
        return HTMLResponse("<h1>webapp.html не найден</h1>", status_code=500)
    return HTMLResponse(WEBAPP_FILE.read_text(encoding="utf-8"))


@app.get("/api/bootstrap")
async def api_bootstrap(x_init_data: str = Header(default="", alias="X-Init-Data")):
    tg_user = verify_init_data(x_init_data)
    uid = int(tg_user["id"])

    conn = get_conn()
    try:
        user = ensure_user(
            conn,
            uid,
            tg_user.get("username", ""),
            tg_user.get("first_name", ""),
        )

        cats = [
            dict(r)
            for r in conn.execute(
                "SELECT id, name, icon, sort_order FROM categories WHERE active = 1 ORDER BY sort_order ASC, id ASC"
            ).fetchall()
        ]

        prods_raw = conn.execute(
            """
            SELECT p.*,
                   (SELECT COUNT(*) FROM stock_items s WHERE s.product_id = p.id AND s.sold = 0) AS auto_stock
            FROM products p
            JOIN categories c ON c.id = p.category_id
            WHERE p.active = 1 AND c.active = 1
            ORDER BY p.sort_order ASC, p.id DESC
            """
        ).fetchall()

        products = []
        for r in prods_raw:
            d = dict(r)
            d["stock"] = d["auto_stock"] if d["delivery_type"] == "auto" else d["manual_stock"]
            products.append(d)

        orders = [
            dict(r)
            for r in conn.execute(
                """
                SELECT id, product_title, price, delivered, status, created_at
                FROM orders
                WHERE user_id = ?
                ORDER BY id DESC
                LIMIT 50
                """,
                (uid,),
            ).fetchall()
        ]

        return {
            "user": {
                "id": user["user_id"],
                "username": user["username"],
                "first_name": user["first_name"],
                "stars": user["stars"],
            },
            "categories": cats,
            "products": products,
            "orders": orders,
        }
    finally:
        conn.close()


@app.post("/api/invoice")
async def api_create_invoice(
    request: Request,
    x_init_data: str = Header(default="", alias="X-Init-Data"),
):
    tg_user = verify_init_data(x_init_data)
    body = await request.json()
    amount = int(body.get("amount", 0))
    if amount < 1 or amount > 100000:
        raise HTTPException(status_code=400, detail="Сумма должна быть от 1 до 100 000 Stars")

    link = await bot.create_invoice_link(
        title=f"Пополнение баланса HUB SHOP",
        description=f"Зачисление {amount} Telegram Stars на внутренний счёт магазина HUB SHOP",
        payload=f"topup:{tg_user['id']}:{amount}:{int(time.time())}",
        currency="XTR",
        prices=[LabeledPrice(label=f"{amount} Stars", amount=amount)],
    )
    return {"invoice_link": link}


@app.post("/api/buy")
async def api_buy(
    request: Request,
    x_init_data: str = Header(default="", alias="X-Init-Data"),
):
    tg_user = verify_init_data(x_init_data)
    uid = int(tg_user["id"])
    body = await request.json()
    product_id = int(body.get("product_id", 0))
    if product_id <= 0:
        raise HTTPException(status_code=400, detail="Некорректный товар")

    now = int(time.time())
    conn = get_conn()
    delivered_text = ""
    order_id = 0
    prod_title = ""
    price = 0
    delivery_type = "auto"

    try:
        conn.execute("BEGIN IMMEDIATE;")
        user = ensure_user(
            conn,
            uid,
            tg_user.get("username", ""),
            tg_user.get("first_name", ""),
        )
        prod = conn.execute(
            "SELECT * FROM products WHERE id = ? AND active = 1", (product_id,)
        ).fetchone()
        if not prod:
            conn.execute("ROLLBACK;")
            raise HTTPException(status_code=404, detail="Товар не найден или снят с продажи")

        prod_title = prod["title"]
        price = int(prod["price"])
        delivery_type = prod["delivery_type"]

        if int(user["stars"]) < price:
            conn.execute("ROLLBACK;")
            raise HTTPException(
                status_code=402,
                detail=f"Недостаточно Stars (нужно {price} ⭐, на балансе {user['stars']} ⭐)",
            )

        stock_row = None
        if delivery_type == "auto":
            stock_row = conn.execute(
                "SELECT id, payload FROM stock_items WHERE product_id = ? AND sold = 0 ORDER BY id ASC LIMIT 1",
                (product_id,),
            ).fetchone()
            if not stock_row:
                conn.execute("ROLLBACK;")
                raise HTTPException(status_code=409, detail="Товар только что закончился")
            delivered_text = stock_row["payload"]
            order_status = "completed"
        else:
            if int(prod["manual_stock"]) <= 0:
                conn.execute("ROLLBACK;")
                raise HTTPException(status_code=409, detail="Товар временно закончился")
            delivered_text = "Оформлено! Администратор скоро отправит товар вам в личные сообщения."
            order_status = "pending"

        conn.execute("UPDATE users SET stars = stars - ? WHERE user_id = ?", (price, uid))
        cur = conn.execute(
            """
            INSERT INTO orders (user_id, product_id, product_title, price, delivered, status, created_at)
            VALUES (?, ?, ?, ?, ?, ?, ?)
            """,
            (uid, product_id, prod_title, price, delivered_text, order_status, now),
        )
        order_id = cur.lastrowid

        if delivery_type == "auto" and stock_row:
            conn.execute(
                "UPDATE stock_items SET sold = 1, order_id = ? WHERE id = ?",
                (order_id, stock_row["id"]),
            )
        else:
            conn.execute(
                "UPDATE products SET manual_stock = manual_stock - 1 WHERE id = ?",
                (product_id,),
            )

        new_balance = conn.execute("SELECT stars FROM users WHERE user_id = ?", (uid,)).fetchone()["stars"]
        conn.execute("COMMIT;")
    except HTTPException:
        raise
    except Exception as e:
        conn.execute("ROLLBACK;")
        log.exception("Ошибка покупки")
        raise HTTPException(status_code=500, detail="Внутренняя ошибка сервера") from e
    finally:
        conn.close()

    # Отправляем чек и товар в чат бота
    async def send_notifications():
        try:
            if delivery_type == "auto":
                await bot.send_message(
                    uid,
                    f"✅ <b>Покупка #{order_id} успешна!</b>\n"
                    f"Товар: <b>{html.escape(prod_title)}</b> ({price} ⭐)\n\n"
                    f"🎁 <b>Ваш товар:</b>\n<code>{html.escape(delivered_text)}</code>\n\n"
                    f"<i>Копия всегда доступна в Mini App → Профиль → Мои заказы.</i>",
                )
            else:
                await bot.send_message(
                    uid,
                    f"🕒 <b>Заказ #{order_id} принят в обработку!</b>\n"
                    f"Товар: <b>{html.escape(prod_title)}</b> ({price} ⭐)\n"
                    f"Администратор получил уведомление и скоро выдаст товар.",
                )
        except Exception as err:
            log.warning("Не удалось отправить чек пользователю %s: %s", uid, err)

        await notify_admins(
            f"🛒 <b>Новый заказ #{order_id}</b>\n"
            f"Товар: <b>{html.escape(prod_title)}</b>\n"
            f"Цена: <b>{price} ⭐</b>\n"
            f"Покупатель: <code>{uid}</code> (@{html.escape(tg_user.get('username') or '-')})\n"
            f"Тип: {'⚡ Автовыдача' if delivery_type == 'auto' else '✋ Ручная выдача'}"
        )

    asyncio.create_task(send_notifications())

    return {
        "ok": True,
        "order": {
            "id": order_id,
            "product_title": prod_title,
            "price": price,
            "delivered": delivered_text,
            "status": order_status,
            "created_at": now,
        },
        "stars": new_balance,
    }


# -------------------- ADMIN PANEL --------------------
def esc(val: Any) -> str:
    return html.escape(str(val or ""))


@app.get("/admin", response_class=HTMLResponse)
async def admin_dashboard(user: str = Depends(check_admin), msg: str = ""):
    conn = get_conn()
    try:
        stats = {
            "users": conn.execute("SELECT COUNT(*) AS c FROM users").fetchone()["c"],
            "orders": conn.execute("SELECT COUNT(*) AS c FROM orders WHERE status != 'refunded'").fetchone()["c"],
            "revenue": conn.execute(
                "SELECT COALESCE(SUM(price), 0) AS s FROM orders WHERE status != 'refunded'"
            ).fetchone()["s"],
            "topups": conn.execute("SELECT COALESCE(SUM(stars), 0) AS s FROM topups").fetchone()["s"],
        }

        categories = conn.execute(
            """
            SELECT c.*,
                   (SELECT COUNT(*) FROM products p WHERE p.category_id = c.id) AS prod_count
            FROM categories c
            ORDER BY c.sort_order ASC, c.id ASC
            """
        ).fetchall()

        products = conn.execute(
            """
            SELECT p.*, c.name AS category_name, c.icon AS category_icon,
                   (SELECT COUNT(*) FROM stock_items s WHERE s.product_id = p.id AND s.sold = 0) AS auto_stock
            FROM products p
            LEFT JOIN categories c ON c.id = p.category_id
            ORDER BY c.sort_order ASC, p.sort_order ASC, p.id DESC
            """
        ).fetchall()

        orders = conn.execute(
            """
            SELECT o.*, u.username, u.first_name
            FROM orders o
            LEFT JOIN users u ON u.user_id = o.user_id
            ORDER BY o.id DESC
            LIMIT 40
            """
        ).fetchall()

        users = conn.execute(
            "SELECT * FROM users ORDER BY stars DESC, created_at DESC LIMIT 30"
        ).fetchall()
    finally:
        conn.close()

    cat_options = "".join(
        f'<option value="{c["id"]}">{esc(c["icon"])} {esc(c["name"])}</option>'
        for c in categories
    )

    cat_rows = ""
    for c in categories:
        badge_cls = "badge-ok" if c["active"] else "badge-off"
        badge_txt = "Активна" if c["active"] else "Скрыта"
        cat_rows += f"""
        <tr>
            <td><b>#{c['id']}</b></td>
            <td style="font-size:20px">{esc(c['icon'])}</td>
            <td><b>{esc(c['name'])}</b></td>
            <td>{c['sort_order']}</td>
            <td>{c['prod_count']} шт.</td>
            <td><span class="badge {badge_cls}">{badge_txt}</span></td>
            <td class="actions">
                <form method="post" action="/admin/category/toggle" style="display:inline">
                    <input type="hidden" name="id" value="{c['id']}">
                    <button class="btn btn-sm" type="submit">{'Скрыть' if c['active'] else 'Показать'}</button>
                </form>
                <form method="post" action="/admin/category/delete" style="display:inline" onsubmit="return confirm('Удалить категорию и ВСЕ её товары?')">
                    <input type="hidden" name="id" value="{c['id']}">
                    <button class="btn btn-sm btn-danger" type="submit">Удалить</button>
                </form>
            </td>
        </tr>
        """

    prod_rows = ""
    for p in products:
        stock_val = p["auto_stock"] if p["delivery_type"] == "auto" else p["manual_stock"]
        dtype = "⚡ Автовыдача" if p["delivery_type"] == "auto" else "✋ Ручная"
        status_cls = "badge-ok" if p["active"] else "badge-off"
        status_txt = "В продаже" if p["active"] else "Скрыт"
        old_p = f'<span style="text-decoration:line-through;opacity:.5;font-size:12px">{p["old_price"]} ⭐</span> ' if p["old_price"] else ""
        stock_form = (
            f"""
            <form method="post" action="/admin/product/stock" class="inline-form">
                <input type="hidden" name="id" value="{p['id']}">
                <textarea name="lines" rows="2" placeholder="Добавить ключи (каждый с новой строки)" required></textarea>
                <button class="btn btn-sm btn-cyan" type="submit">+ Сток</button>
            </form>
            """
            if p["delivery_type"] == "auto"
            else f"""
            <form method="post" action="/admin/product/manual_stock" class="inline-form">
                <input type="hidden" name="id" value="{p['id']}">
                <input type="number" name="manual_stock" value="{p['manual_stock']}" min="0" style="width:70px">
                <button class="btn btn-sm btn-cyan" type="submit">Ок</button>
            </form>
            """
        )

        prod_rows += f"""
        <tr>
            <td><b>#{p['id']}</b></td>
            <td><span class="cat-pill">{esc(p['category_icon'])} {esc(p['category_name'])}</span></td>
            <td>
                <div style="font-weight:700">{esc(p['icon'])} {esc(p['title'])} {f'<span class="tag">{esc(p["badge"])}</span>' if p['badge'] else ''}</div>
                <div style="font-size:12px;color:#94a3b8;max-width:260px">{esc(p['description'][:90])}</div>
            </td>
            <td>{old_p}<b>{p['price']} ⭐</b></td>
            <td>{dtype}</td>
            <td><b>{stock_val} шт.</b></td>
            <td>{stock_form}</td>
            <td><span class="badge {status_cls}">{status_txt}</span></td>
            <td class="actions">
                <form method="post" action="/admin/product/toggle" style="display:inline">
                    <input type="hidden" name="id" value="{p['id']}">
                    <button class="btn btn-sm" type="submit">{'Скрыть' if p['active'] else 'Вкл'}</button>
                </form>
                <form method="post" action="/admin/product/delete" style="display:inline" onsubmit="return confirm('Удалить товар навсегда?')">
                    <input type="hidden" name="id" value="{p['id']}">
                    <button class="btn btn-sm btn-danger" type="submit">✕</button>
                </form>
            </td>
        </tr>
        """

    order_rows = ""
    for o in orders:
        st_map = {
            "completed": ("badge-ok", "Выдан"),
            "pending": ("badge-warn", "Ждёт выдачи"),
            "refunded": ("badge-off", "Возврат"),
        }
        s_cls, s_txt = st_map.get(o["status"], ("badge-off", o["status"]))
        fulfill_html = ""
        if o["status"] == "pending":
            fulfill_html = f"""
            <form method="post" action="/admin/order/fulfill" class="inline-form">
                <input type="hidden" name="order_id" value="{o['id']}">
                <input type="text" name="delivered" placeholder="Ключ / данные для клиента" required>
                <button class="btn btn-sm btn-cyan" type="submit">Выдать</button>
            </form>
            """
        refund_html = ""
        if o["status"] != "refunded":
            refund_html = f"""
            <form method="post" action="/admin/order/refund" style="display:inline" onsubmit="return confirm('Вернуть {o['price']} Stars на баланс пользователя?')">
                <input type="hidden" name="order_id" value="{o['id']}">
                <button class="btn btn-sm btn-danger" type="submit">Возврат ⭐</button>
            </form>
            """

        order_rows += f"""
        <tr>
            <td><b>#{o['id']}</b></td>
            <td><code>{o['user_id']}</code><br><small style="color:#94a3b8">@{esc(o['username'] or o['first_name'] or '-')}</small></td>
            <td><b>{esc(o['product_title'])}</b></td>
            <td><b>{o['price']} ⭐</b></td>
            <td><pre class="code-box">{esc(o['delivered'])}</pre>{fulfill_html}</td>
            <td><span class="badge {s_cls}">{s_txt}</span></td>
            <td>{refund_html}</td>
        </tr>
        """

    user_rows = ""
    for u in users:
        user_rows += f"""
        <tr>
            <td><code>{u['user_id']}</code></td>
            <td>{esc(u['first_name'])} <small style="color:#94a3b8">@{esc(u['username'] or '-')}</small></td>
            <td><b>{u['stars']} ⭐</b></td>
            <td>
                <form method="post" action="/admin/user/stars" class="inline-form">
                    <input type="hidden" name="user_id" value="{u['user_id']}">
                    <input type="number" name="delta" placeholder="+100 / -50" required style="width:95px">
                    <button class="btn btn-sm btn-cyan" type="submit">Применить</button>
                </form>
            </td>
        </tr>
        """

    alert_html = f'<div class="alert">{esc(msg)}</div>' if msg else ""

    page = f"""<!doctype html>
<html lang="ru">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<title>HUB SHOP — Панель управления</title>
<style>
  :root {{
    --bg: #070b19;
    --glass: rgba(17, 25, 54, 0.65);
    --border: rgba(0, 229, 255, 0.22);
    --cyan: #00e5ff;
    --pink: #ff2a85;
    --purple: #7b2cbf;
    --text: #f1f5f9;
    --muted: #94a3b8;
  }}
  * {{ box-sizing: border-box; }}
  body {{
    margin: 0; font-family: -apple-system, BlinkMacSystemFont, "Segoe UI", Roboto, sans-serif;
    background: radial-gradient(circle at 15% 15%, rgba(0,229,255,.16), transparent 40%),
                radial-gradient(circle at 85% 20%, rgba(255,42,133,.16), transparent 45%),
                radial-gradient(circle at 50% 90%, rgba(123,44,191,.2), transparent 50%),
                var(--bg);
    color: var(--text); min-height: 100vh; padding: 24px;
  }}
  .wrap {{ max-width: 1280px; margin: 0 auto; }}
  .topbar {{
    display: flex; justify-content: space-between; align-items: center; flex-wrap: wrap; gap: 16px;
    background: var(--glass); backdrop-filter: blur(20px); border: 1px solid var(--border);
    border-radius: 20px; padding: 18px 24px; margin-bottom: 24px;
    box-shadow: 0 12px 40px rgba(0,0,0,.45);
  }}
  .brand {{ display: flex; align-items: center; gap: 14px; }}
  .logo {{
    width: 44px; height: 44px; border-radius: 14px;
    background: linear-gradient(135deg, var(--cyan), var(--purple), var(--pink));
    display: grid; place-items: center; font-weight: 900; font-size: 18px; color: #fff;
    box-shadow: 0 0 24px rgba(0,229,255,.4);
  }}
  h1 {{ margin: 0; font-size: 20px; letter-spacing: .5px; }}
  .sub {{ color: var(--muted); font-size: 13px; }}
  .stats {{ display: grid; grid-template-columns: repeat(auto-fit, minmax(200px, 1fr)); gap: 16px; margin-bottom: 24px; }}
  .stat-card {{
    background: var(--glass); backdrop-filter: blur(18px); border: 1px solid rgba(255,255,255,.1);
    border-radius: 18px; padding: 18px 20px;
  }}
  .stat-card .lbl {{ color: var(--muted); font-size: 12px; text-transform: uppercase; letter-spacing: .8px; }}
  .stat-card .val {{
    font-size: 26px; font-weight: 800; margin-top: 6px;
    background: linear-gradient(90deg, #fff, var(--cyan)); -webkit-background-clip: text; -webkit-text-fill-color: transparent;
  }}
  .grid-2 {{ display: grid; grid-template-columns: 1fr 1.6fr; gap: 20px; margin-bottom: 24px; }}
  @media (max-width: 960px) {{ .grid-2 {{ grid-template-columns: 1fr; }} }}
  .card {{
    background: var(--glass); backdrop-filter: blur(20px); border: 1px solid rgba(255,255,255,.11);
    border-radius: 20px; padding: 22px; margin-bottom: 24px; box-shadow: 0 10px 35px rgba(0,0,0,.35);
  }}
  .card h2 {{ margin: 0 0 16px; font-size: 17px; display: flex; align-items: center; gap: 8px; }}
  .form-grid {{ display: grid; grid-template-columns: 1fr 1fr; gap: 12px; }}
  .form-full {{ grid-column: 1 / -1; }}
  label {{ display: block; font-size: 12px; color: var(--muted); margin-bottom: 5px; }}
  input, select, textarea {{
    width: 100%; background: rgba(7, 11, 25, 0.75); border: 1px solid rgba(255,255,255,.14);
    color: #fff; border-radius: 12px; padding: 10px 12px; font-size: 13px; outline: none;
  }}
  input:focus, select:focus, textarea:focus {{ border-color: var(--cyan); box-shadow: 0 0 0 3px rgba(0,229,255,.15); }}
  .btn {{
    background: rgba(255,255,255,.1); color: #fff; border: 1px solid rgba(255,255,255,.15);
    padding: 10px 16px; border-radius: 12px; font-weight: 600; font-size: 13px; cursor: pointer; transition: .2s;
  }}
  .btn:hover {{ background: rgba(255,255,255,.18); transform: translateY(-1px); }}
  .btn-primary {{
    background: linear-gradient(135deg, var(--cyan), #3b82f6, var(--pink)); border: none; color: #fff;
    box-shadow: 0 6px 20px rgba(0,229,255,.28);
  }}
  .btn-cyan {{ background: rgba(0,229,255,.18); border-color: rgba(0,229,255,.4); color: var(--cyan); }}
  .btn-danger {{ background: rgba(255,42,133,.18); border-color: rgba(255,42,133,.4); color: #ff7eb3; }}
  .btn-sm {{ padding: 6px 10px; font-size: 12px; border-radius: 9px; }}
  .table-wrap {{ overflow-x: auto; }}
  table {{ width: 100%; border-collapse: collapse; font-size: 13px; }}
  th {{ text-align: left; color: var(--muted); font-weight: 600; padding: 10px 12px; border-bottom: 1px solid rgba(255,255,255,.1); }}
  td {{ padding: 12px; border-bottom: 1px solid rgba(255,255,255,.06); vertical-align: middle; }}
  .badge {{ padding: 4px 10px; border-radius: 99px; font-size: 11px; font-weight: 700; }}
  .badge-ok {{ background: rgba(16,185,129,.2); color: #34d399; border: 1px solid rgba(16,185,129,.35); }}
  .badge-warn {{ background: rgba(245,158,11,.2); color: #fbbf24; border: 1px solid rgba(245,158,11,.35); }}
  .badge-off {{ background: rgba(148,163,184,.18); color: #cbd5e1; }}
  .cat-pill {{ background: rgba(0,229,255,.12); border: 1px solid rgba(0,229,255,.25); padding: 4px 10px; border-radius: 99px; font-size: 12px; white-space: nowrap; }}
  .tag {{ background: linear-gradient(90deg, var(--pink), var(--purple)); padding: 2px 7px; border-radius: 6px; font-size: 10px; margin-left: 6px; }}
  .inline-form {{ display: flex; gap: 6px; align-items: center; }}
  .code-box {{ margin: 0; background: rgba(0,0,0,.45); padding: 6px 8px; border-radius: 8px; font-size: 11px; max-width: 240px; white-space: pre-wrap; word-break: break-all; }}
  .alert {{
    background: rgba(0,229,255,.16); border: 1px solid var(--cyan); color: #fff;
    padding: 12px 18px; border-radius: 14px; margin-bottom: 20px; font-weight: 600;
  }}
</style>
</head>
<body>
<div class="wrap">
  <div class="topbar">
    <div class="brand">
      <div class="logo">HS</div>
      <div>
        <h1>HUB SHOP — Админ-панель</h1>
        <div class="sub">Управление категориями, витриной, автовыдачей и заказами</div>
      </div>
    </div>
    <a href="/" target="_blank" class="btn btn-cyan" style="text-decoration:none">Открыть витрину ↗</a>
  </div>

  {alert_html}

  <div class="stats">
    <div class="stat-card"><div class="lbl">Пользователей</div><div class="val">{stats['users']}</div></div>
    <div class="stat-card"><div class="lbl">Успешных заказов</div><div class="val">{stats['orders']}</div></div>
    <div class="stat-card"><div class="lbl">Оборот магазина</div><div class="val">{stats['revenue']} ⭐</div></div>
    <div class="stat-card"><div class="lbl">Пополнено Stars</div><div class="val">{stats['topups']} ⭐</div></div>
  </div>

  <div class="grid-2">
    <!-- СОЗДАНИЕ КАТЕГОРИИ -->
    <div class="card" style="margin-bottom:0">
      <h2>🗂 Новая категория</h2>
      <form method="post" action="/admin/category/create" class="form-grid">
        <div>
          <label>Иконка (эмодзи)</label>
          <input type="text" name="icon" value="🔥" required>
        </div>
        <div>
          <label>Порядок сортировки</label>
          <input type="number" name="sort_order" value="10" required>
        </div>
        <div class="form-full">
          <label>Название категории</label>
          <input type="text" name="name" placeholder="Например: Подписки, Игры, Промокоды" required>
        </div>
        <div class="form-full">
          <button class="btn btn-primary" type="submit" style="width:100%">+ Создать категорию</button>
        </div>
      </form>
    </div>

    <!-- ДОБАВЛЕНИЕ ТОВАРА В КАТЕГОРИЮ -->
    <div class="card" style="margin-bottom:0">
      <h2>🛍 Добавить товар в категорию</h2>
      <form method="post" action="/admin/product/create" class="form-grid">
        <div>
          <label>Категория *</label>
          <select name="category_id" required>{cat_options}</select>
        </div>
        <div>
          <label>Название товара *</label>
          <input type="text" name="title" placeholder="Telegram Premium / Ключ / Аккаунт" required>
        </div>
        <div>
          <label>Цена (Stars ⭐) *</label>
          <input type="number" name="price" min="1" placeholder="100" required>
        </div>
        <div>
          <label>Старая цена (зачёркнутая, 0 = нет)</label>
          <input type="number" name="old_price" min="0" value="0">
        </div>
        <div>
          <label>Иконка (эмодзи)</label>
          <input type="text" name="icon" value="💎">
        </div>
        <div>
          <label>Бейдж (необязательно)</label>
          <input type="text" name="badge" placeholder="ХИТ / -30% / NEW">
        </div>
        <div>
          <label>Тип выдачи</label>
          <select name="delivery_type">
            <option value="auto">⚡ Автовыдача (из списка ключей)</option>
            <option value="manual">✋ Ручная выдача админом</option>
          </select>
        </div>
        <div>
          <label>Кол-во (только для ручной выдачи)</label>
          <input type="number" name="manual_stock" min="0" value="10">
        </div>
        <div class="form-full">
          <label>Ссылка на картинку (необязательно, иначе будет красивая карточка с иконкой)</label>
          <input type="url" name="image_url" placeholder="https://...">
        </div>
        <div class="form-full">
          <label>Описание товара</label>
          <textarea name="description" rows="2" placeholder="Подробности, инструкция по активации, гарантия..."></textarea>
        </div>
        <div class="form-full">
          <label>Сток для автовыдачи (каждый ключ / аккаунт с новой строки)</label>
          <textarea name="stock_lines" rows="3" placeholder="KEY-1111-AAAA&#10;KEY-2222-BBBB"></textarea>
        </div>
        <div class="form-full">
          <button class="btn btn-primary" type="submit" style="width:100%">+ Добавить товар в витрину</button>
        </div>
      </form>
    </div>
  </div>

  <!-- СПИСОК КАТЕГОРИЙ -->
  <div class="card">
    <h2>📁 Категории магазина ({len(categories)})</h2>
    <div class="table-wrap">
      <table>
        <thead><tr><th>ID</th><th>Иконка</th><th>Название</th><th>Сортировка</th><th>Товаров</th><th>Статус</th><th>Действия</th></tr></thead>
        <tbody>{cat_rows or '<tr><td colspan="7">Категорий пока нет</td></tr>'}</tbody>
      </table>
    </div>
  </div>

  <!-- СПИСОК ТОВАРОВ -->
  <div class="card">
    <h2>📦 Товары по категориям ({len(products)})</h2>
    <div class="table-wrap">
      <table>
        <thead><tr><th>ID</th><th>Категория</th><th>Товар</th><th>Цена</th><th>Выдача</th><th>Остаток</th><th>Пополнить сток</th><th>Статус</th><th>Действия</th></tr></thead>
        <tbody>{prod_rows or '<tr><td colspan="9">Товаров пока нет</td></tr>'}</tbody>
      </table>
    </div>
  </div>

  <!-- ПОСЛЕДНИЕ ЗАКАЗЫ -->
  <div class="card">
    <h2>🧾 Последние заказы</h2>
    <div class="table-wrap">
      <table>
        <thead><tr><th>#</th><th>Покупатель</th><th>Товар</th><th>Сумма</th><th>Выданные данные</th><th>Статус</th><th>Возврат</th></tr></thead>
        <tbody>{order_rows or '<tr><td colspan="7">Заказов пока нет</td></tr>'}</tbody>
      </table>
    </div>
  </div>

  <!-- ПОЛЬЗОВАТЕЛИ -->
  <div class="card">
    <h2>👥 Пользователи и балансы</h2>
    <div class="table-wrap">
      <table>
        <thead><tr><th>User ID</th><th>Имя / Username</th><th>Баланс</th><th>Изменить баланс</th></tr></thead>
        <tbody>{user_rows or '<tr><td colspan="4">Пользователей пока нет</td></tr>'}</tbody>
      </table>
    </div>
  </div>
</div>
</body>
</html>"""
    return HTMLResponse(page)


@app.post("/admin/category/create")
async def admin_cat_create(
    user: str = Depends(check_admin),
    name: str = Form(...),
    icon: str = Form("✨"),
    sort_order: int = Form(100),
):
    conn = get_conn()
    try:
        conn.execute(
            "INSERT INTO categories (name, icon, sort_order, active) VALUES (?, ?, ?, 1)",
            (name.strip(), icon.strip() or "✨", int(sort_order)),
        )
    finally:
        conn.close()
    return RedirectResponse("/admin?msg=Категория+создана", status_code=303)


@app.post("/admin/category/toggle")
async def admin_cat_toggle(user: str = Depends(check_admin), id: int = Form(...)):
    conn = get_conn()
    try:
        conn.execute("UPDATE categories SET active = 1 - active WHERE id = ?", (id,))
    finally:
        conn.close()
    return RedirectResponse("/admin?msg=Статус+категории+обновлён", status_code=303)


@app.post("/admin/category/delete")
async def admin_cat_delete(user: str = Depends(check_admin), id: int = Form(...)):
    conn = get_conn()
    try:
        conn.execute("DELETE FROM categories WHERE id = ?", (id,))
    finally:
        conn.close()
    return RedirectResponse("/admin?msg=Категория+удалена", status_code=303)


@app.post("/admin/product/create")
async def admin_prod_create(
    user: str = Depends(check_admin),
    category_id: int = Form(...),
    title: str = Form(...),
    price: int = Form(...),
    old_price: int = Form(0),
    icon: str = Form("💎"),
    badge: str = Form(""),
    delivery_type: str = Form("auto"),
    manual_stock: int = Form(0),
    image_url: str = Form(""),
    description: str = Form(""),
    stock_lines: str = Form(""),
):
    now = int(time.time())
    conn = get_conn()
    try:
        cur = conn.execute(
            """
            INSERT INTO products
            (category_id, title, description, icon, image_url, badge, price, old_price, delivery_type, manual_stock, active)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 1)
            """,
            (
                category_id,
                title.strip(),
                description.strip(),
                icon.strip() or "💎",
                image_url.strip(),
                badge.strip(),
                max(1, int(price)),
                max(0, int(old_price)),
                "manual" if delivery_type == "manual" else "auto",
                max(0, int(manual_stock)),
            ),
        )
        prod_id = cur.lastrowid
        if delivery_type == "auto" and stock_lines.strip():
            lines = [ln.strip() for ln in stock_lines.splitlines() if ln.strip()]
            conn.executemany(
                "INSERT INTO stock_items (product_id, payload, sold, created_at) VALUES (?, ?, 0, ?)",
                [(prod_id, ln, now) for ln in lines],
            )
    finally:
        conn.close()
    return RedirectResponse("/admin?msg=Товар+добавлен+в+категорию", status_code=303)


@app.post("/admin/product/stock")
async def admin_prod_stock(
    user: str = Depends(check_admin),
    id: int = Form(...),
    lines: str = Form(...),
):
    now = int(time.time())
    items = [ln.strip() for ln in lines.splitlines() if ln.strip()]
    if items:
        conn = get_conn()
        try:
            conn.executemany(
                "INSERT INTO stock_items (product_id, payload, sold, created_at) VALUES (?, ?, 0, ?)",
                [(id, ln, now) for ln in items],
            )
        finally:
            conn.close()
    return RedirectResponse(f"/admin?msg=Добавлено+{len(items)}+шт.+в+сток", status_code=303)


@app.post("/admin/product/manual_stock")
async def admin_prod_manual_stock(
    user: str = Depends(check_admin),
    id: int = Form(...),
    manual_stock: int = Form(...),
):
    conn = get_conn()
    try:
        conn.execute("UPDATE products SET manual_stock = ? WHERE id = ?", (max(0, manual_stock), id))
    finally:
        conn.close()
    return RedirectResponse("/admin?msg=Остаток+обновлён", status_code=303)


@app.post("/admin/product/toggle")
async def admin_prod_toggle(user: str = Depends(check_admin), id: int = Form(...)):
    conn = get_conn()
    try:
        conn.execute("UPDATE products SET active = 1 - active WHERE id = ?", (id,))
    finally:
        conn.close()
    return RedirectResponse("/admin?msg=Статус+товара+изменён", status_code=303)


@app.post("/admin/product/delete")
async def admin_prod_delete(user: str = Depends(check_admin), id: int = Form(...)):
    conn = get_conn()
    try:
        conn.execute("DELETE FROM products WHERE id = ?", (id,))
    finally:
        conn.close()
    return RedirectResponse("/admin?msg=Товар+удалён", status_code=303)


@app.post("/admin/order/fulfill")
async def admin_order_fulfill(
    user: str = Depends(check_admin),
    order_id: int = Form(...),
    delivered: str = Form(...),
):
    conn = get_conn()
    target_uid = 0
    prod_title = ""
    try:
        row = conn.execute("SELECT * FROM orders WHERE id = ?", (order_id,)).fetchone()
        if row:
            target_uid = row["user_id"]
            prod_title = row["product_title"]
            conn.execute(
                "UPDATE orders SET delivered = ?, status = 'completed' WHERE id = ?",
                (delivered.strip(), order_id),
            )
    finally:
        conn.close()

    if target_uid:
        try:
            await bot.send_message(
                target_uid,
                f"🎁 <b>Ваш заказ #{order_id} выполнен!</b>\n"
                f"Товар: <b>{html.escape(prod_title)}</b>\n\n"
                f"📦 <b>Данные:</b>\n<code>{html.escape(delivered.strip())}</code>",
            )
        except Exception as e:
            log.warning("Не удалось отправить заказ пользователю %s: %s", target_uid, e)

    return RedirectResponse("/admin?msg=Заказ+выдан+клиенту", status_code=303)


@app.post("/admin/order/refund")
async def admin_order_refund(user: str = Depends(check_admin), order_id: int = Form(...)):
    conn = get_conn()
    try:
        conn.execute("BEGIN IMMEDIATE;")
        row = conn.execute("SELECT * FROM orders WHERE id = ?", (order_id,)).fetchone()
        if row and row["status"] != "refunded":
            conn.execute("UPDATE orders SET status = 'refunded' WHERE id = ?", (order_id,))
            conn.execute(
                "UPDATE users SET stars = stars + ? WHERE user_id = ?",
                (row["price"], row["user_id"]),
            )
        conn.execute("COMMIT;")
    except Exception:
        conn.execute("ROLLBACK;")
        raise
    finally:
        conn.close()
    return RedirectResponse("/admin?msg=Stars+возвращены+на+баланс+покупателя", status_code=303)


@app.post("/admin/user/stars")
async def admin_user_stars(
    user: str = Depends(check_admin),
    user_id: int = Form(...),
    delta: int = Form(...),
):
    conn = get_conn()
    try:
        ensure_user(conn, user_id)
        conn.execute(
            "UPDATE users SET stars = MAX(0, stars + ?) WHERE user_id = ?",
            (delta, user_id),
        )
    finally:
        conn.close()
    return RedirectResponse("/admin?msg=Баланс+пользователя+обновлён", status_code=303)


if __name__ == "__main__":
    import uvicorn

    uvicorn.run("main:app", host="0.0.0.0", port=PORT, reload=False)
