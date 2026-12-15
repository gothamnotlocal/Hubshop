from __future__ import annotations

from contextlib import contextmanager
import hashlib
import hmac
import html
import json
import os
import secrets
import sqlite3
from typing import Any
from urllib.parse import parse_qsl, quote, urlparse
from urllib.request import Request as UrlRequest, urlopen

from fastapi import APIRouter, Depends, Form, HTTPException, Request, status
from fastapi.responses import HTMLResponse, RedirectResponse
from fastapi.security import HTTPBasic, HTTPBasicCredentials

DB_PATH = os.getenv("HUB_SHOP_DB", "hub_shop.db")
ADMIN_USER = os.getenv("ADMIN_USER", "admin")
ADMIN_PASSWORD = os.getenv("ADMIN_PASSWORD", "")
BOT_TOKEN = os.getenv("BOT_TOKEN", "").strip()
ADMIN_TG_ID = int(os.getenv("ADMIN_TG_ID", "0") or "0")

security = HTTPBasic(auto_error=False)
router = APIRouter(prefix="/admin", tags=["hub_shop_admin"])


def _conn() -> sqlite3.Connection:
    db_dir = os.path.dirname(DB_PATH)
    if db_dir:
        os.makedirs(db_dir, exist_ok=True)
    conn = sqlite3.connect(DB_PATH, timeout=15)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA journal_mode=WAL")
    conn.execute("PRAGMA foreign_keys=ON")
    return conn


@contextmanager
def rd():
    conn = _conn()
    try:
        yield conn
    finally:
        conn.close()


@contextmanager
def tx():
    conn = _conn()
    try:
        conn.execute("BEGIN IMMEDIATE")
        yield conn
        conn.execute("COMMIT")
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()


def init_db() -> None:
    with tx() as conn:
        conn.executescript(
            """
            CREATE TABLE IF NOT EXISTS users (
                user_id INTEGER PRIMARY KEY,
                username TEXT DEFAULT '',
                full_name TEXT DEFAULT '',
                created_at TEXT NOT NULL DEFAULT (datetime('now'))
            );

            CREATE TABLE IF NOT EXISTS categories (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                name TEXT NOT NULL UNIQUE,
                icon TEXT NOT NULL DEFAULT '📁',
                sort_order INTEGER NOT NULL DEFAULT 0,
                is_active INTEGER NOT NULL DEFAULT 1
            );

            CREATE TABLE IF NOT EXISTS products (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                category_id INTEGER REFERENCES categories(id) ON DELETE SET NULL,
                title TEXT NOT NULL,
                description TEXT NOT NULL DEFAULT '',
                kind TEXT NOT NULL DEFAULT 'item',
                variant TEXT NOT NULL DEFAULT '',
                icon TEXT NOT NULL DEFAULT '📦',
                badge TEXT NOT NULL DEFAULT '',
                image_url TEXT NOT NULL DEFAULT '',
                old_price INTEGER NOT NULL DEFAULT 0,
                price INTEGER NOT NULL DEFAULT 0,
                stock INTEGER NOT NULL DEFAULT 0,
                is_active INTEGER NOT NULL DEFAULT 1
            );

            CREATE TABLE IF NOT EXISTS orders (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                user_id INTEGER NOT NULL,
                username TEXT NOT NULL DEFAULT '',
                full_name TEXT NOT NULL DEFAULT '',
                category_name TEXT NOT NULL DEFAULT '',
                product_id INTEGER REFERENCES products(id) ON DELETE SET NULL,
                item_title TEXT NOT NULL,
                variant TEXT NOT NULL DEFAULT '',
                qty INTEGER NOT NULL DEFAULT 1,
                total_price INTEGER NOT NULL DEFAULT 0,
                delivery_type TEXT NOT NULL DEFAULT 'pickup',
                status TEXT NOT NULL DEFAULT 'new',
                note TEXT DEFAULT '',
                created_at TEXT NOT NULL DEFAULT (datetime('now'))
            );

            CREATE TABLE IF NOT EXISTS settings (
                key TEXT PRIMARY KEY,
                value TEXT NOT NULL
            );
            """
        )
        for col_sql in [
            "ALTER TABLE products ADD COLUMN description TEXT NOT NULL DEFAULT ''",
            "ALTER TABLE products ADD COLUMN icon TEXT NOT NULL DEFAULT '📦'",
            "ALTER TABLE products ADD COLUMN badge TEXT NOT NULL DEFAULT ''",
            "ALTER TABLE products ADD COLUMN image_url TEXT NOT NULL DEFAULT ''",
            "ALTER TABLE products ADD COLUMN old_price INTEGER NOT NULL DEFAULT 0",
            "ALTER TABLE categories ADD COLUMN icon TEXT NOT NULL DEFAULT '📁'",
            "ALTER TABLE orders ADD COLUMN username TEXT NOT NULL DEFAULT ''",
            "ALTER TABLE orders ADD COLUMN full_name TEXT NOT NULL DEFAULT ''",
            "ALTER TABLE orders ADD COLUMN category_name TEXT NOT NULL DEFAULT ''",
        ]:
            try:
                conn.execute(col_sql)
            except sqlite3.OperationalError:
                pass

        conn.execute(
            "INSERT OR IGNORE INTO settings (key, value) VALUES ('manager_contact', '@manager')"
        )
        conn.execute(
            "INSERT OR IGNORE INTO settings (key, value) VALUES ('shop_note', 'Каталог HUB SHOP · Оформление заказа напрямую менеджеру')"
        )
        conn.execute(
            "INSERT OR IGNORE INTO categories (name, icon, sort_order, is_active) VALUES ('Жидкости', '💧', 1, 1)"
        )
        conn.execute(
            "INSERT OR IGNORE INTO categories (name, icon, sort_order, is_active) VALUES ('Устройства', '⚡', 2, 1)"
        )
        conn.execute(
            "INSERT OR IGNORE INTO categories (name, icon, sort_order, is_active) VALUES ('Аксессуары', '✨', 3, 1)"
        )


def verify_telegram_webapp_user(init_data: str) -> dict[str, Any] | None:
    if not init_data or not BOT_TOKEN:
        return None
    pairs = dict(parse_qsl(init_data, keep_blank_values=True))
    received_hash = pairs.pop("hash", "")
    if not received_hash:
        return None
    data_check_string = "\n".join(f"{k}={v}" for k, v in sorted(pairs.items()))
    secret_key = hmac.new(b"WebAppData", BOT_TOKEN.encode("utf-8"), hashlib.sha256).digest()
    calculated_hash = hmac.new(
        secret_key, data_check_string.encode("utf-8"), hashlib.sha256
    ).hexdigest()
    if not hmac.compare_digest(calculated_hash, received_hash):
        return None
    raw_user = pairs.get("user")
    if not raw_user:
        return None
    try:
        user_obj = json.loads(raw_user)
        return user_obj if isinstance(user_obj, dict) else None
    except Exception:
        return None


def is_tg_admin_user_id(user_id: int | None) -> bool:
    return bool(ADMIN_TG_ID and user_id and int(user_id) == ADMIN_TG_ID)


def resolve_webapp_admin(request: Request, init_data: str = "", tg_id: int | None = None) -> int | None:
    if not ADMIN_TG_ID:
        return None
    verified = verify_telegram_webapp_user(init_data)
    if verified and verified.get("id") is not None:
        uid = int(verified["id"])
        return uid if uid == ADMIN_TG_ID else None
    if not init_data and tg_id is not None and int(tg_id) == ADMIN_TG_ID:
        return int(tg_id)
    header_tg = request.headers.get("x-tg-user-id", "").strip()
    if not init_data and header_tg.isdigit() and int(header_tg) == ADMIN_TG_ID:
        return int(header_tg)
    return None


def send_tg_message(chat_id: int, text: str, parse_mode: str = "HTML") -> None:
    if not BOT_TOKEN or not chat_id:
        return
    try:
        url = f"https://api.telegram.org/bot{BOT_TOKEN}/sendMessage"
        body = (
            f"chat_id={chat_id}&text={quote(text)}&parse_mode={quote(parse_mode)}"
            "&disable_web_page_preview=true"
        ).encode("utf-8")
        req = UrlRequest(
            url,
            data=body,
            headers={"Content-Type": "application/x-www-form-urlencoded"},
            method="POST",
        )
        with urlopen(req, timeout=6):
            pass
    except Exception:
        pass


def notify_user(user_id: int, text: str) -> None:
    if user_id and user_id > 0:
        send_tg_message(int(user_id), text, parse_mode="HTML")


def notify_manager(text: str) -> None:
    if ADMIN_TG_ID and ADMIN_TG_ID > 0:
        send_tg_message(int(ADMIN_TG_ID), text, parse_mode="HTML")


def admin_dep(credentials: HTTPBasicCredentials | None = Depends(security)) -> str:
    if len(ADMIN_PASSWORD) < 8:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="Set ADMIN_PASSWORD (>= 8 chars) in environment",
        )
    if not credentials:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Unauthorized",
            headers={"WWW-Authenticate": "Basic"},
        )
    ok_user = secrets.compare_digest(credentials.username, ADMIN_USER)
    ok_pass = secrets.compare_digest(credentials.password, ADMIN_PASSWORD)
    if not (ok_user and ok_pass):
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Unauthorized",
            headers={"WWW-Authenticate": "Basic"},
        )
    return credentials.username


def check_same_origin(request: Request) -> None:
    origin = request.headers.get("origin") or request.headers.get("referer")
    if not origin:
        return
    parsed = urlparse(origin)
    host = request.headers.get("host", "")
    if parsed.netloc and host and parsed.netloc != host:
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="Bad origin")


def _esc(val: Any) -> str:
    return html.escape(str(val if val is not None else ""))


def _redir(msg: str) -> RedirectResponse:
    return RedirectResponse(url=f"/admin?m={quote(msg)}", status_code=status.HTTP_303_SEE_OTHER)


def add_category_record(name: str, icon: str = "📁", sort_order: int = 0) -> bool:
    clean_name = name.strip()
    if not clean_name:
        return False
    clean_icon = (icon or "📁").strip()[:8] or "📁"
    with tx() as conn:
        conn.execute(
            """
            INSERT INTO categories (name, icon, sort_order, is_active)
            VALUES (?, ?, ?, 1)
            ON CONFLICT(name) DO UPDATE SET
                icon = excluded.icon,
                sort_order = excluded.sort_order,
                is_active = 1
            """,
            (clean_name, clean_icon, int(sort_order)),
        )
    return True


def add_product_record(
    category_id: int,
    kind: str,
    title: str,
    variant: str,
    price: int,
    stock: int,
    description: str = "",
    icon: str = "📦",
    badge: str = "",
    image_url: str = "",
    old_price: int = 0,
) -> int:
    clean_title = title.strip()
    if not clean_title:
        return 0
    with tx() as conn:
        cat_row = conn.execute("SELECT id FROM categories WHERE id=?", (category_id,)).fetchone()
        valid_cat_id = int(cat_row["id"]) if cat_row else None
        if valid_cat_id is None:
            first_cat = conn.execute("SELECT id FROM categories ORDER BY sort_order, id LIMIT 1").fetchone()
            valid_cat_id = int(first_cat["id"]) if first_cat else None

    variants = [v.strip() for v in variant.split("|") if v.strip()] or [""]
    clean_icon = (icon or "📦").strip()[:8] or "📦"
    clean_badge = (badge or "").strip()[:24]
    clean_img = (image_url or "").strip()
    clean_desc = (description or "").strip()
    p_price = max(0, int(price))
    p_old = max(0, int(old_price))
    p_stock = max(0, int(stock))

    with tx() as conn:
        for v in variants:
            conn.execute(
                """
                INSERT INTO products (
                    category_id, title, description, kind, variant,
                    icon, badge, image_url, old_price, price, stock, is_active
                )
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 1)
                """,
                (
                    valid_cat_id,
                    clean_title,
                    clean_desc,
                    (kind or "item").strip(),
                    v,
                    clean_icon,
                    clean_badge,
                    clean_img,
                    p_old,
                    p_price,
                    p_stock,
                ),
            )
    return len(variants)


CSS = """
<style>
  * { box-sizing: border-box; }
  body {
    font-family: system-ui, -apple-system, sans-serif;
    margin: 0;
    background: radial-gradient(circle at 15% 0%, #101b42 0%, #060916 65%);
    color: #f1f5f9;
    min-height: 100vh;
  }
  .wrap { max-width: 1200px; margin: 0 auto; padding: 20px; }
  h1 {
    margin: 0 0 6px;
    font-size: 24px;
    background: linear-gradient(90deg, #00e5ff, #c084fc, #ff2a85);
    -webkit-background-clip: text;
    -webkit-text-fill-color: transparent;
  }
  .sub { color: #94a3b8; font-size: 13px; margin-bottom: 18px; }
  .msg {
    background: rgba(20, 83, 45, 0.55);
    border: 1px solid rgba(52, 211, 153, 0.45);
    color: #bbf7d0;
    padding: 10px 14px;
    border-radius: 12px;
    margin-bottom: 16px;
  }
  .grid { display: grid; grid-template-columns: repeat(4, 1fr); gap: 12px; margin-bottom: 18px; }
  .card {
    background: rgba(15, 22, 48, 0.72);
    backdrop-filter: blur(18px);
    border: 1px solid rgba(255, 255, 255, 0.12);
    border-radius: 18px;
    padding: 16px;
    margin-bottom: 16px;
    box-shadow: 0 12px 28px rgba(0, 0, 0, 0.35), inset 0 1px 0 rgba(255, 255, 255, 0.14);
  }
  .stat-num { font-size: 22px; font-weight: 800; margin-top: 4px; color: #00e5ff; }
  .stat-lbl { color: #94a3b8; font-size: 12px; }
  h2 { margin: 0 0 12px; font-size: 16px; color: #f8fafc; }
  form.row { display: flex; flex-wrap: wrap; gap: 8px; align-items: center; }
  input, select, button {
    background: rgba(8, 12, 28, 0.85);
    color: #f8fafc;
    border: 1px solid rgba(255, 255, 255, 0.16);
    border-radius: 10px;
    padding: 8px 11px;
    font-size: 13px;
  }
  input:focus, select:focus { outline: none; border-color: #00e5ff; }
  button {
    background: linear-gradient(135deg, #00c6ff, #7c3aed, #ff2a85);
    border: none;
    color: #fff;
    font-weight: 700;
    cursor: pointer;
  }
  button.secondary { background: rgba(255, 255, 255, 0.08); border: 1px solid rgba(255, 255, 255, 0.16); }
  button.danger { background: rgba(185, 28, 28, 0.65); border: 1px solid rgba(248, 113, 113, 0.35); }
  table { width: 100%; border-collapse: collapse; font-size: 13px; }
  th, td { text-align: left; padding: 9px 8px; border-bottom: 1px solid rgba(255, 255, 255, 0.08); vertical-align: middle; }
  th { color: #94a3b8; font-weight: 600; }
  .muted { color: #94a3b8; font-size: 12px; }
  @media (max-width: 820px) { .grid { grid-template-columns: repeat(2, 1fr); } }
</style>
"""


@router.get("", response_class=HTMLResponse)
@router.get("/", response_class=HTMLResponse)
def dashboard(m: str = "", _: str = Depends(admin_dep)) -> HTMLResponse:
    init_db()
    with rd() as conn:
        cats_cnt = conn.execute("SELECT COUNT(*) FROM categories WHERE is_active=1").fetchone()[0]
        products_cnt = conn.execute("SELECT COUNT(*) FROM products WHERE is_active=1").fetchone()[0]
        stock_total = conn.execute("SELECT COALESCE(SUM(stock), 0) FROM products").fetchone()[0]
        orders_cnt = conn.execute("SELECT COUNT(*) FROM orders").fetchone()[0]

        categories = conn.execute("SELECT * FROM categories ORDER BY sort_order, id").fetchall()
        products = conn.execute(
            """
            SELECT p.*, c.name AS cat_name, c.icon AS cat_icon
            FROM products p
            LEFT JOIN categories c ON c.id = p.category_id
            ORDER BY p.id DESC
            """
        ).fetchall()
        orders = conn.execute("SELECT * FROM orders ORDER BY id DESC LIMIT 40").fetchall()
        settings_rows = conn.execute("SELECT key, value FROM settings").fetchall()
        cfg = {r["key"]: r["value"] for r in settings_rows}

    cat_opts = "".join(
        f'<option value="{c["id"]}">{_esc(c["icon"])} {_esc(c["name"])}</option>' for c in categories
    )

    cat_list_rows = "".join(
        f"""
        <tr>
          <td>#{c['id']}</td>
          <td><b>{_esc(c['icon'])} {_esc(c['name'])}</b></td>
          <td>{int(c['sort_order'])}</td>
          <td>{'Активна' if c['is_active'] else 'Скрыта'}</td>
          <td>
            <form class="row" method="post" action="/admin/category/delete" style="display:inline">
              <input type="hidden" name="category_id" value="{c['id']}">
              <button type="submit" class="danger">Удалить</button>
            </form>
          </td>
        </tr>
        """
        for c in categories
    )

    prod_rows = []
    for p in products:
        cat_label = f"{p['cat_icon'] or '📁'} {p['cat_name']}" if p["cat_name"] else "Без категории"
        prod_rows.append(
            f"""
            <tr>
              <td>#{p['id']}</td>
              <td><b>{_esc(p['icon'])} {_esc(p['title'])}</b><div class="muted">{_esc(cat_label)} · {_esc(p['description'])}</div></td>
              <td>{_esc(p['variant'])}</td>
              <td>{_esc(p['price'])}</td>
              <td><b>{_esc(p['stock'])}</b> шт.</td>
              <td>{'Активен' if p['is_active'] else 'Скрыт'}</td>
              <td>
                <form class="row" method="post" action="/admin/product/stock">
                  <input type="hidden" name="product_id" value="{p['id']}">
                  <input type="number" name="delta" value="5" style="width:72px">
                  <button type="submit" class="secondary">+/- сток</button>
                </form>
              </td>
              <td>
                <form class="row" method="post" action="/admin/product/toggle" style="display:inline">
                  <input type="hidden" name="product_id" value="{p['id']}">
                  <button type="submit" class="secondary">{'Скрыть' if p['is_active'] else 'Включить'}</button>
                </form>
                <form class="row" method="post" action="/admin/product/delete" style="display:inline">
                  <input type="hidden" name="product_id" value="{p['id']}">
                  <button type="submit" class="danger">Удалить</button>
                </form>
              </td>
            </tr>
            """
        )

    order_rows = []
    for o in orders:
        who = f"@{o['username']}" if o["username"] else (o["full_name"] or f"ID {o['user_id']}")
        note_part = f" · <i>{_esc(o['note'])}</i>" if o["note"] else ""
        order_rows.append(
            f"""
            <tr>
              <td>#{o['id']}</td>
              <td>{_esc(who)} <span class="muted">({o['user_id']})</span></td>
              <td><b>{_esc(o['item_title'])}</b> <span class="muted">[{_esc(o['category_name'])}] {_esc(o['variant'])}</span> × {o['qty']}{note_part}</td>
              <td>{_esc(o['total_price'])}</td>
              <td>{_esc(o['delivery_type'])}</td>
              <td><b>{_esc(o['status'])}</b></td>
              <td>
                <form class="row" method="post" action="/admin/order/status">
                  <input type="hidden" name="order_id" value="{o['id']}">
                  <select name="status">
                    <option value="new" {'selected' if o['status']=='new' else ''}>new</option>
                    <option value="confirmed" {'selected' if o['status']=='confirmed' else ''}>confirmed</option>
                    <option value="done" {'selected' if o['status']=='done' else ''}>done</option>
                    <option value="cancelled" {'selected' if o['status']=='cancelled' else ''}>cancelled</option>
                  </select>
                  <button type="submit" class="secondary">Ок</button>
                </form>
              </td>
            </tr>
            """
        )

    msg_html = f'<div class="msg">{_esc(m)}</div>' if m else ""

    html_doc = f"""<!doctype html>
<html lang="ru">
<head>
  <meta charset="utf-8">
  <title>HUB SHOP — Админ-панель</title>
  {CSS}
</head>
<body>
<div class="wrap">
  <h1>HUB SHOP · Админ-панель</h1>
  <div class="sub">Управление категориями, товарами в категориях и заказами покупателей</div>
  {msg_html}

  <div class="grid">
    <div class="card"><div class="stat-lbl">Категорий</div><div class="stat-num">{cats_cnt}</div></div>
    <div class="card"><div class="stat-lbl">Активных товаров</div><div class="stat-num">{products_cnt}</div></div>
    <div class="card"><div class="stat-lbl">На складе</div><div class="stat-num">{stock_total} шт.</div></div>
    <div class="card"><div class="stat-lbl">Всего заказов</div><div class="stat-num">{orders_cnt}</div></div>
  </div>

  <div class="card">
    <h2>1. Добавить категорию каталога</h2>
    <form class="row" method="post" action="/admin/category/add" style="margin-bottom:12px">
      <input type="text" name="icon" value="📁" style="width:65px" title="Иконка/эмодзи">
      <input type="text" name="name" placeholder="Название категории (например, Худи / Жидкости / Гаджеты)" required style="min-width:260px">
      <input type="number" name="sort_order" value="10" style="width:85px" title="Порядок">
      <button type="submit">+ Добавить категорию</button>
    </form>
    <table>
      <thead>
        <tr><th>ID</th><th>Категория</th><th>Порядок</th><th>Статус</th><th>Действие</th></tr>
      </thead>
      <tbody>{cat_list_rows or '<tr><td colspan="5" class="muted">Категорий нет</td></tr>'}</tbody>
    </table>
  </div>

  <div class="card">
    <h2>2. Добавить товар в выбранную категорию</h2>
    <form class="row" method="post" action="/admin/product/add">
      <select name="category_id" required>{cat_opts}</select>
      <input type="text" name="icon" value="📦" style="width:65px" title="Эмодзи">
      <input type="text" name="title" placeholder="Название товара" required style="min-width:200px">
      <input type="text" name="variant" placeholder="Вариант / вкус / размер (через | создаст несколько)" style="min-width:210px">
      <input type="number" name="price" placeholder="Цена" min="0" required style="width:95px">
      <input type="number" name="old_price" placeholder="Старая цена" min="0" style="width:105px">
      <input type="number" name="stock" placeholder="Остаток" value="10" min="0" style="width:85px">
      <input type="text" name="badge" placeholder="Бейдж (HIT / NEW)" style="width:120px">
      <input type="text" name="image_url" placeholder="URL фото (необязательно)" style="min-width:180px">
      <input type="text" name="description" placeholder="Описание товара" style="min-width:220px">
      <button type="submit">+ Добавить товар</button>
    </form>
  </div>

  <div class="card">
    <h2>Товары по категориям и остатки</h2>
    <table>
      <thead>
        <tr>
          <th>ID</th><th>Товар и категория</th><th>Вариант</th><th>Цена</th><th>Сток</th><th>Статус</th><th>Склад</th><th>Действия</th>
        </tr>
      </thead>
      <tbody>{''.join(prod_rows) or '<tr><td colspan="8" class="muted">Товаров пока нет</td></tr>'}</tbody>
    </table>
  </div>

  <div class="card">
    <h2>Заказы (также приходят менеджеру в Telegram)</h2>
    <table>
      <thead>
        <tr><th>ID</th><th>Покупатель</th><th>Товар</th><th>Сумма</th><th>Получение</th><th>Статус</th><th>Сменить</th></tr>
      </thead>
      <tbody>{''.join(order_rows) or '<tr><td colspan="7" class="muted">Заказов пока нет</td></tr>'}</tbody>
    </table>
  </div>

  <div class="card">
    <h2>Настройки витрины</h2>
    <form class="row" method="post" action="/admin/settings">
      <input type="text" name="manager_contact" value="{_esc(cfg.get('manager_contact', ''))}" placeholder="Контакт менеджера (@username)" style="width:220px">
      <input type="text" name="shop_note" value="{_esc(cfg.get('shop_note', ''))}" placeholder="Текст шапки магазина" style="width:420px">
      <button type="submit">Сохранить</button>
    </form>
  </div>
</div>
</body>
</html>
"""
    return HTMLResponse(content=html_doc)


@router.post("/category/add")
def add_category(
    request: Request,
    name: str = Form(...),
    icon: str = Form("📁"),
    sort_order: int = Form(10),
    _: str = Depends(admin_dep),
) -> RedirectResponse:
    check_same_origin(request)
    if not add_category_record(name, icon=icon, sort_order=sort_order):
        return _redir("Укажи название категории")
    return _redir(f"Категория «{name.strip()}» добавлена")


@router.post("/category/delete")
def delete_category(
    request: Request,
    category_id: int = Form(...),
    _: str = Depends(admin_dep),
) -> RedirectResponse:
    check_same_origin(request)
    with tx() as conn:
        conn.execute("DELETE FROM categories WHERE id=?", (category_id,))
    return _redir(f"Категория #{category_id} удалена")


@router.post("/product/add")
def add_product(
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
    _: str = Depends(admin_dep),
) -> RedirectResponse:
    check_same_origin(request)
    added = add_product_record(
        category_id=category_id,
        kind=kind,
        title=title,
        variant=variant,
        price=price,
        stock=stock,
        description=description,
        icon=icon,
        badge=badge,
        image_url=image_url,
        old_price=old_price,
    )
    if added <= 0:
        return _redir("Укажи название товара")
    return _redir(f"Добавлено товаров: {added}")


@router.post("/product/stock")
def change_stock(
    request: Request,
    product_id: int = Form(...),
    delta: int = Form(...),
    _: str = Depends(admin_dep),
) -> RedirectResponse:
    check_same_origin(request)
    with tx() as conn:
        row = conn.execute("SELECT stock FROM products WHERE id=?", (product_id,)).fetchone()
        if not row:
            return _redir("Товар не найден")
        new_stock = max(0, int(row["stock"]) + delta)
        conn.execute("UPDATE products SET stock=? WHERE id=?", (new_stock, product_id))
    return _redir(f"Остаток товара #{product_id} обновлён: {new_stock} шт.")


@router.post("/product/toggle")
def toggle_product(
    request: Request,
    product_id: int = Form(...),
    _: str = Depends(admin_dep),
) -> RedirectResponse:
    check_same_origin(request)
    with tx() as conn:
        conn.execute(
            "UPDATE products SET is_active = CASE WHEN is_active=1 THEN 0 ELSE 1 END WHERE id=?",
            (product_id,),
        )
    return _redir(f"Статус товара #{product_id} изменён")


@router.post("/product/delete")
def delete_product(
    request: Request,
    product_id: int = Form(...),
    _: str = Depends(admin_dep),
) -> RedirectResponse:
    check_same_origin(request)
    with tx() as conn:
        conn.execute("DELETE FROM products WHERE id=?", (product_id,))
    return _redir(f"Товар #{product_id} удалён")


@router.post("/order/status")
def set_order_status(
    request: Request,
    order_id: int = Form(...),
    status_val: str = Form(..., alias="status"),
    _: str = Depends(admin_dep),
) -> RedirectResponse:
    check_same_origin(request)
    if status_val not in {"new", "confirmed", "done", "cancelled"}:
        return _redir("Некорректный статус")
    with tx() as conn:
        row = conn.execute("SELECT user_id, item_title FROM orders WHERE id=?", (order_id,)).fetchone()
        if not row:
            return _redir("Заказ не найден")
        conn.execute("UPDATE orders SET status=? WHERE id=?", (status_val, order_id))
    notify_user(int(row["user_id"]), f"Статус заказа #{order_id} (<b>{html.escape(str(row['item_title']))}</b>): <b>{status_val}</b>")
    return _redir(f"Заказ #{order_id} -> {status_val}")


@router.post("/settings")
def save_settings(
    request: Request,
    manager_contact: str = Form(""),
    shop_note: str = Form(""),
    _: str = Depends(admin_dep),
) -> RedirectResponse:
    check_same_origin(request)
    with tx() as conn:
        conn.execute(
            "INSERT OR REPLACE INTO settings (key, value) VALUES ('manager_contact', ?)",
            (manager_contact.strip(),),
        )
        conn.execute(
            "INSERT OR REPLACE INTO settings (key, value) VALUES ('shop_note', ?)",
            (shop_note.strip(),),
        )
    return _redir("Настройки сохранены")
