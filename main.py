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
from typing import Any
from urllib.parse import parse_qsl

from aiogram import Bot, Dispatcher, Router
from aiogram.client.default import DefaultBotProperties
from aiogram.enums import ParseMode
from aiogram.filters import Command, CommandStart
from aiogram.types import InlineKeyboardButton, InlineKeyboardMarkup, MenuButtonWebApp, Message, WebAppInfo
from dotenv import load_dotenv
from fastapi import Depends, FastAPI, Form, Header, HTTPException, Request, status
from fastapi.responses import HTMLResponse, RedirectResponse
from fastapi.security import HTTPBasic, HTTPBasicCredentials

load_dotenv()

logging.basicConfig(level=logging.INFO, format="%(asctime)s [%(levelname)s] %(message)s")
log = logging.getLogger("hubshop_catalog")

BOT_TOKEN = os.getenv("BOT_TOKEN", "").strip()
ADMIN_PASSWORD = os.getenv("ADMIN_PASSWORD", "").strip()
ADMIN_IDS = {
    int(x.strip())
    for x in os.getenv("ADMIN_IDS", "").split(",")
    if x.strip().isdigit()
}
WEBAPP_URL = os.getenv("WEBAPP_URL", "").strip().rstrip("/")
DB_PATH = os.getenv("DB_PATH", "hubshop_catalog.sqlite3").strip()
PORT = int(os.getenv("PORT", "8080"))

if not BOT_TOKEN:
    raise RuntimeError("Не задан BOT_TOKEN")
if not ADMIN_PASSWORD or len(ADMIN_PASSWORD) < 6:
    raise RuntimeError("Не задан ADMIN_PASSWORD (минимум 6 символов)")

BASE_DIR = Path(__file__).resolve().parent
WEBAPP_FILE = BASE_DIR / "webapp.html"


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
                icon TEXT NOT NULL DEFAULT '📦',
                image_url TEXT NOT NULL DEFAULT '',
                badge TEXT NOT NULL DEFAULT '',
                price INTEGER NOT NULL DEFAULT 0,
                old_price INTEGER NOT NULL DEFAULT 0,
                stock INTEGER NOT NULL DEFAULT 1,
                active INTEGER NOT NULL DEFAULT 1,
                sort_order INTEGER NOT NULL DEFAULT 100,
                FOREIGN KEY (category_id) REFERENCES categories(id) ON DELETE CASCADE
            );

            CREATE TABLE IF NOT EXISTS inquiries (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                user_id INTEGER,
                username TEXT DEFAULT '',
                first_name TEXT DEFAULT '',
                items_json TEXT NOT NULL,
                note TEXT DEFAULT '',
                created_at INTEGER NOT NULL
            );
            """
        )

        if conn.execute("SELECT COUNT(*) AS c FROM categories").fetchone()["c"] == 0:
            cur = conn.execute(
                "INSERT INTO categories (name, icon, sort_order, active) VALUES (?, ?, ?, 1)",
                ("Новинки", "🔥", 10),
            )
            cat_id = cur.lastrowid
            conn.execute(
                """
                INSERT INTO products (category_id, title, description, icon, badge, price, old_price, stock, active, sort_order)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, 1, 10)
                """,
                (
                    cat_id,
                    "Пример товара HUB SHOP",
                    "Добавьте свои категории и товары в панели администратора по адресу /admin.",
                    "💎",
                    "NEW",
                    1990,
                    2490,
                    10,
                ),
            )
    finally:
        conn.close()


def parse_tg_user(init_data: str) -> dict[str, Any] | None:
    if not init_data:
        return None
    parsed = dict(parse_qsl(init_data, keep_blank_values=True))
    received_hash = parsed.pop("hash", None)
    if not received_hash:
        return None
    data_check_string = "\n".join(f"{k}={v}" for k, v in sorted(parsed.items()))
    secret_key = hmac.new(b"WebAppData", BOT_TOKEN.encode("utf-8"), hashlib.sha256).digest()
    calc_hash = hmac.new(secret_key, data_check_string.encode("utf-8"), hashlib.sha256).hexdigest()
    if not hmac.compare_digest(calc_hash, received_hash):
        return None
    raw_user = parsed.get("user")
    if not raw_user:
        return None
    try:
        return json.loads(raw_user)
    except Exception:
        return None


bot = Bot(token=BOT_TOKEN, default=DefaultBotProperties(parse_mode=ParseMode.HTML))
dp = Dispatcher()
router = Router()
dp.include_router(router)


@router.message(CommandStart())
async def cmd_start(message: Message) -> None:
    kb = None
    if WEBAPP_URL.startswith("https://"):
        kb = InlineKeyboardMarkup(
            inline_keyboard=[
                [InlineKeyboardButton(text="🛍 Открыть каталог HUB SHOP", web_app=WebAppInfo(url=WEBAPP_URL))]
            ]
        )
    await message.answer(
        "✨ <b>HUB SHOP</b>\n\nОткрой витрину каталога кнопкой ниже, чтобы посмотреть товары по категориям.",
        reply_markup=kb,
    )


@router.message(Command("admin"))
async def cmd_admin(message: Message) -> None:
    if message.from_user.id not in ADMIN_IDS:
        return
    url = f"{WEBAPP_URL}/admin" if WEBAPP_URL else "/admin"
    await message.answer(f"🛠 Админка каталога: <code>{html.escape(url)}</code>\nЛогин: <code>admin</code>")


@asynccontextmanager
async def lifespan(app: FastAPI):
    init_db()
    if WEBAPP_URL.startswith("https://"):
        try:
            await bot.set_chat_menu_button(
                menu_button=MenuButtonWebApp(text="Каталог", web_app=WebAppInfo(url=WEBAPP_URL))
            )
        except Exception as e:
            log.warning("Не удалось поставить MenuButtonWebApp: %s", e)
    task = asyncio.create_task(dp.start_polling(bot, handle_signals=False))
    try:
        yield
    finally:
        task.cancel()
        await bot.session.close()


app = FastAPI(title="HUB SHOP Catalog", lifespan=lifespan)
security = HTTPBasic()


def check_admin(credentials: HTTPBasicCredentials = Depends(security)) -> str:
    ok_u = secrets.compare_digest(credentials.username.encode("utf-8"), b"admin")
    ok_p = secrets.compare_digest(credentials.password.encode("utf-8"), ADMIN_PASSWORD.encode("utf-8"))
    if not (ok_u and ok_p):
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Неверный логин или пароль",
            headers={"WWW-Authenticate": 'Basic realm="HUB SHOP Admin"'},
        )
    return credentials.username


@app.get("/", response_class=HTMLResponse)
async def index() -> HTMLResponse:
    if not WEBAPP_FILE.exists():
        return HTMLResponse("<h1>webapp.html не найден</h1>", status_code=500)
    return HTMLResponse(WEBAPP_FILE.read_text(encoding="utf-8"))


@app.get("/api/catalog")
async def api_catalog():
    conn = get_conn()
    try:
        cats = [
            dict(r)
            for r in conn.execute(
                "SELECT id, name, icon, sort_order FROM categories WHERE active = 1 ORDER BY sort_order ASC, id ASC"
            ).fetchall()
        ]
        prods = [
            dict(r)
            for r in conn.execute(
                """
                SELECT p.*
                FROM products p
                JOIN categories c ON c.id = p.category_id
                WHERE p.active = 1 AND c.active = 1
                ORDER BY p.sort_order ASC, p.id DESC
                """
            ).fetchall()
        ]
        return {"categories": cats, "products": prods}
    finally:
        conn.close()


@app.post("/api/inquiry")
async def api_inquiry(request: Request, x_init_data: str = Header(default="", alias="X-Init-Data")):
    tg_user = parse_tg_user(x_init_data)
    body = await request.json()
    items = body.get("items") or []
    note = str(body.get("note") or "").strip()[:400]
    if not items:
        raise HTTPException(status_code=400, detail="Список пуст")

    now = int(time.time())
    uid = int(tg_user["id"]) if tg_user and "id" in tg_user else None
    uname = str(tg_user.get("username") or "") if tg_user else ""
    fname = str(tg_user.get("first_name") or "") if tg_user else ""

    conn = get_conn()
    try:
        conn.execute(
            "INSERT INTO inquiries (user_id, username, first_name, items_json, note, created_at) VALUES (?, ?, ?, ?, ?, ?)",
            (uid, uname, fname, json.dumps(items, ensure_ascii=False), note, now),
        )
    finally:
        conn.close()

    lines = [f"• {html.escape(str(it.get('title', '')))} × {int(it.get('qty', 1))} ({int(it.get('price', 0))} ₽)" for it in items]
    text = (
        "📩 <b>Новая заявка из каталога HUB SHOP</b>\n"
        f"Клиент: <code>{uid or '-'}</code> (@{html.escape(uname or fname or '-')})\n\n"
        + "\n".join(lines)
        + (f"\n\n💬 Комментарий: <i>{html.escape(note)}</i>" if note else "")
    )
    for aid in ADMIN_IDS:
        try:
            await bot.send_message(aid, text)
        except Exception:
            pass

    return {"ok": True}


def esc(v: Any) -> str:
    return html.escape(str(v or ""))


@app.get("/admin", response_class=HTMLResponse)
async def admin_page(user: str = Depends(check_admin), msg: str = ""):
    conn = get_conn()
    try:
        categories = conn.execute(
            """
            SELECT c.*, (SELECT COUNT(*) FROM products p WHERE p.category_id = c.id) AS prod_count
            FROM categories c ORDER BY c.sort_order ASC, c.id ASC
            """
        ).fetchall()
        products = conn.execute(
            """
            SELECT p.*, c.name AS cat_name, c.icon AS cat_icon
            FROM products p LEFT JOIN categories c ON c.id = p.category_id
            ORDER BY c.sort_order ASC, p.sort_order ASC, p.id DESC
            """
        ).fetchall()
        inquiries = conn.execute("SELECT * FROM inquiries ORDER BY id DESC LIMIT 25").fetchall()
    finally:
        conn.close()

    cat_opts = "".join(
        f'<option value="{c["id"]}">{esc(c["icon"])} {esc(c["name"])}</option>' for c in categories
    )
    cat_rows = "".join(
        f"""
        <tr>
          <td>#{c['id']}</td>
          <td style="font-size:20px">{esc(c['icon'])}</td>
          <td><b>{esc(c['name'])}</b></td>
          <td>{c['sort_order']}</td>
          <td>{c['prod_count']}</td>
          <td>{'Активна' if c['active'] else 'Скрыта'}</td>
          <td>
            <form method="post" action="/admin/category/toggle" style="display:inline">
              <input type="hidden" name="id" value="{c['id']}">
              <button class="btn btn-sm" type="submit">{'Скрыть' if c['active'] else 'Показать'}</button>
            </form>
            <form method="post" action="/admin/category/delete" style="display:inline" onsubmit="return confirm('Удалить категорию и её товары?')">
              <input type="hidden" name="id" value="{c['id']}">
              <button class="btn btn-sm btn-danger" type="submit">Удалить</button>
            </form>
          </td>
        </tr>
        """
        for c in categories
    )

    prod_rows = "".join(
        f"""
        <tr>
          <td>#{p['id']}</td>
          <td>{esc(p['cat_icon'])} {esc(p['cat_name'])}</td>
          <td><b>{esc(p['icon'])} {esc(p['title'])}</b><br><small style="color:#94a3b8">{esc(p['description'][:80])}</small></td>
          <td><b>{p['price']} ₽</b></td>
          <td>{p['stock']} шт.</td>
          <td>{'В каталоге' if p['active'] else 'Скрыт'}</td>
          <td>
            <form method="post" action="/admin/product/toggle" style="display:inline">
              <input type="hidden" name="id" value="{p['id']}">
              <button class="btn btn-sm" type="submit">{'Скрыть' if p['active'] else 'Показать'}</button>
            </form>
            <form method="post" action="/admin/product/delete" style="display:inline" onsubmit="return confirm('Удалить товар?')">
              <input type="hidden" name="id" value="{p['id']}">
              <button class="btn btn-sm btn-danger" type="submit">✕</button>
            </form>
          </td>
        </tr>
        """
        for p in products
    )

    inq_rows = ""
    for q in inquiries:
        try:
            arr = json.loads(q["items_json"])
            s_items = ", ".join(f"{x.get('title')} ×{x.get('qty')}" for x in arr)
        except Exception:
            s_items = q["items_json"]
        inq_rows += f"""
        <tr>
          <td>#{q['id']}</td>
          <td><code>{q['user_id'] or '-'}</code> <small>@{esc(q['username'] or q['first_name'] or '-')}</small></td>
          <td>{esc(s_items)}</td>
          <td>{esc(q['note'])}</td>
        </tr>
        """

    alert = f'<div class="alert">{esc(msg)}</div>' if msg else ""

    return HTMLResponse(
        f"""<!doctype html>
<html lang="ru">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<title>HUB SHOP — Админка каталога</title>
<style>
  body {{ margin:0; font-family:-apple-system,BlinkMacSystemFont,"Segoe UI",Roboto,sans-serif; background:#060a18; color:#f8fafc; padding:24px; }}
  .wrap {{ max-width:1200px; margin:0 auto; }}
  .grid-2 {{ display:grid; grid-template-columns:1fr 1.5fr; gap:20px; margin-bottom:22px; }}
  @media(max-width:900px){{ .grid-2 {{ grid-template-columns:1fr; }} }}
  .card {{ background:rgba(16,24,54,.78); border:1px solid rgba(255,255,255,.12); border-radius:20px; padding:20px; margin-bottom:20px; }}
  h1,h2 {{ margin:0 0 14px; }}
  label {{ display:block; font-size:12px; color:#94a3b8; margin-bottom:5px; }}
  input,select,textarea {{ width:100%; background:#070c1e; border:1px solid rgba(255,255,255,.15); color:#fff; border-radius:12px; padding:10px 12px; font-size:13px; margin-bottom:10px; }}
  .btn {{ background:rgba(255,255,255,.1); color:#fff; border:1px solid rgba(255,255,255,.16); padding:9px 14px; border-radius:11px; font-weight:700; cursor:pointer; }}
  .btn-primary {{ background:linear-gradient(135deg,#00e5ff,#4f46e5,#ff2a85); border:none; width:100%; padding:12px; font-size:14px; }}
  .btn-danger {{ background:rgba(255,42,133,.2); border-color:rgba(255,42,133,.4); color:#ff85b8; }}
  .btn-sm {{ padding:6px 10px; font-size:12px; }}
  table {{ width:100%; border-collapse:collapse; font-size:13px; }}
  th,td {{ text-align:left; padding:10px; border-bottom:1px solid rgba(255,255,255,.07); }}
  th {{ color:#94a3b8; }}
  .alert {{ background:rgba(0,229,255,.15); border:1px solid #00e5ff; padding:12px 16px; border-radius:12px; margin-bottom:16px; }}
</style>
</head>
<body>
<div class="wrap">
  <div style="display:flex;justify-content:space-between;align-items:center;margin-bottom:20px;">
    <h1>HUB SHOP — Управление каталогом</h1>
    <a href="/" target="_blank" class="btn" style="text-decoration:none">Открыть витрину ↗</a>
  </div>
  {alert}
  <div class="grid-2">
    <div class="card">
      <h2>+ Новая категория</h2>
      <form method="post" action="/admin/category/create">
        <label>Название</label>
        <input type="text" name="name" placeholder="Например: Одежда, Электроника, Аксессуары" required>
        <label>Иконка (эмодзи)</label>
        <input type="text" name="icon" value="✨">
        <label>Порядок</label>
        <input type="number" name="sort_order" value="10">
        <button class="btn btn-primary" type="submit">Создать категорию</button>
      </form>
    </div>

    <div class="card">
      <h2>+ Добавить товар в категорию</h2>
      <form method="post" action="/admin/product/create">
        <label>Категория</label>
        <select name="category_id" required>{cat_opts}</select>
        <label>Название товара</label>
        <input type="text" name="title" required>
        <label>Цена</label>
        <input type="number" name="price" min="0" value="0" required>
        <label>Старая цена (0 — если нет)</label>
        <input type="number" name="old_price" min="0" value="0">
        <label>Наличие (шт.)</label>
        <input type="number" name="stock" min="0" value="10" required>
        <label>Иконка (эмодзи) или ссылка на фото</label>
        <input type="text" name="icon" value="📦">
        <input type="url" name="image_url" placeholder="https://... (необязательно)">
        <label>Бейдж (например: ХИТ, NEW)</label>
        <input type="text" name="badge" placeholder="Необязательно">
        <label>Описание</label>
        <textarea name="description" rows="2"></textarea>
        <button class="btn btn-primary" type="submit">Добавить товар</button>
      </form>
    </div>
  </div>

  <div class="card">
    <h2>Категории</h2>
    <table>
      <thead><tr><th>ID</th><th>Иконка</th><th>Название</th><th>Порядок</th><th>Товаров</th><th>Статус</th><th>Действия</th></tr></thead>
      <tbody>{cat_rows or '<tr><td colspan="7">Пусто</td></tr>'}</tbody>
    </table>
  </div>

  <div class="card">
    <h2>Товары</h2>
    <table>
      <thead><tr><th>ID</th><th>Категория</th><th>Товар</th><th>Цена</th><th>Наличие</th><th>Статус</th><th>Действия</th></tr></thead>
      <tbody>{prod_rows or '<tr><td colspan="7">Пусто</td></tr>'}</tbody>
    </table>
  </div>

  <div class="card">
    <h2>Заявки из каталога</h2>
    <table>
      <thead><tr><th>#</th><th>Клиент</th><th>Товары</th><th>Комментарий</th></tr></thead>
      <tbody>{inq_rows or '<tr><td colspan="4">Заявок пока нет</td></tr>'}</tbody>
    </table>
  </div>
</div>
</body>
</html>"""
    )


@app.post("/admin/category/create")
async def admin_cat_create(user: str = Depends(check_admin), name: str = Form(...), icon: str = Form("✨"), sort_order: int = Form(100)):
    conn = get_conn()
    try:
        conn.execute("INSERT INTO categories (name, icon, sort_order, active) VALUES (?, ?, ?, 1)", (name.strip(), icon.strip() or "✨", int(sort_order)))
    finally:
        conn.close()
    return RedirectResponse("/admin?msg=Категория+добавлена", status_code=303)


@app.post("/admin/category/toggle")
async def admin_cat_toggle(user: str = Depends(check_admin), id: int = Form(...)):
    conn = get_conn()
    try:
        conn.execute("UPDATE categories SET active = 1 - active WHERE id = ?", (id,))
    finally:
        conn.close()
    return RedirectResponse("/admin?msg=Обновлено", status_code=303)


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
    price: int = Form(0),
    old_price: int = Form(0),
    stock: int = Form(1),
    icon: str = Form("📦"),
    image_url: str = Form(""),
    badge: str = Form(""),
    description: str = Form(""),
):
    conn = get_conn()
    try:
        conn.execute(
            """
            INSERT INTO products (category_id, title, description, icon, image_url, badge, price, old_price, stock, active)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, 1)
            """,
            (category_id, title.strip(), description.strip(), icon.strip() or "📦", image_url.strip(), badge.strip(), max(0, int(price)), max(0, int(old_price)), max(0, int(stock))),
        )
    finally:
        conn.close()
    return RedirectResponse("/admin?msg=Товар+добавлен", status_code=303)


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


if __name__ == "__main__":
    import uvicorn
    uvicorn.run("main:app", host="0.0.0.0", port=PORT, reload=False)
