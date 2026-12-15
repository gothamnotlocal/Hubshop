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
        conn.commit()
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
                balance INTEGER NOT NULL DEFAULT 0,
                age_verified INTEGER NOT NULL DEFAULT 0,
                created_at TEXT NOT NULL DEFAULT (datetime('now'))
            );

            CREATE TABLE IF NOT EXISTS categories (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                name TEXT NOT NULL UNIQUE,
                sort_order INTEGER NOT NULL DEFAULT 0,
                is_active INTEGER NOT NULL DEFAULT 1
            );

            CREATE TABLE IF NOT EXISTS products (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                category_id INTEGER REFERENCES categories(id) ON DELETE SET NULL,
                title TEXT NOT NULL,
                kind TEXT NOT NULL DEFAULT 'liquid',
                variant TEXT NOT NULL DEFAULT '',
                price INTEGER NOT NULL DEFAULT 0,
                stock INTEGER NOT NULL DEFAULT 0,
                is_active INTEGER NOT NULL DEFAULT 1
            );

            CREATE TABLE IF NOT EXISTS orders (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                user_id INTEGER NOT NULL,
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
        conn.execute(
            "INSERT OR IGNORE INTO settings (key, value) VALUES ('manager_contact', '@manager')"
        )
        conn.execute(
            "INSERT OR IGNORE INTO settings (key, value) VALUES ('shop_note', '18+ only. Уточняйте наличие перед выдачей.')"
        )
        conn.execute(
            "INSERT OR IGNORE INTO categories (name, sort_order, is_active) VALUES ('Жидкости', 1, 1)"
        )
        conn.execute(
            "INSERT OR IGNORE INTO categories (name, sort_order, is_active) VALUES ('Устройства и испарители', 2, 1)"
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
    # Фолбэк для прямого перехода/теста по tg_id из запроса, если initData пустой
    if not init_data and tg_id is not None and int(tg_id) == ADMIN_TG_ID:
        return int(tg_id)
    header_tg = request.headers.get("x-tg-user-id", "").strip()
    if not init_data and header_tg.isdigit() and int(header_tg) == ADMIN_TG_ID:
        return int(header_tg)
    return None


def notify_user(user_id: int, text: str) -> None:
    if not BOT_TOKEN or user_id <= 0:
        return
    try:
        url = f"https://api.telegram.org/bot{BOT_TOKEN}/sendMessage"
        payload = f"chat_id={user_id}&text={quote(text)}".encode("utf-8")
        req = UrlRequest(
            url,
            data=payload,
            headers={"Content-Type": "application/x-www-form-urlencoded"},
            method="POST",
        )
        with urlopen(req, timeout=5):
            pass
    except Exception:
        pass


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


def add_product_record(
    category_id: int,
    kind: str,
    title: str,
    variant: str,
    price: int,
    stock: int,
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
    with tx() as conn:
        for v in variants:
            conn.execute(
                """
                INSERT INTO products (category_id, title, kind, variant, price, stock, is_active)
                VALUES (?, ?, ?, ?, ?, ?, 1)
                """,
                (valid_cat_id, clean_title, kind, v, max(0, int(price)), max(0, int(stock))),
            )
    return len(variants)


CSS = """
<style>
  * { box-sizing: border-box; }
  body { font-family: system-ui, -apple-system, sans-serif; margin: 0; background: #0f1115; color: #e6e8ee; }
  .wrap { max-width: 1180px; margin: 0 auto; padding: 20px; }
  h1 { margin: 0 0 8px; font-size: 22px; }
  .sub { color: #9aa2b2; font-size: 13px; margin-bottom: 18px; }
  .msg { background: #173326; border: 1px solid #2b6e4e; color: #b7f0d2; padding: 10px 14px; border-radius: 8px; margin-bottom: 16px; }
  .grid { display: grid; grid-template-columns: repeat(4, 1fr); gap: 12px; margin-bottom: 18px; }
  .card { background: #171a21; border: 1px solid #262b36; border-radius: 10px; padding: 14px; margin-bottom: 16px; }
  .stat-num { font-size: 22px; font-weight: 700; margin-top: 4px; }
  .stat-lbl { color: #9aa2b2; font-size: 12px; }
  h2 { margin: 0 0 12px; font-size: 16px; }
  form.row { display: flex; flex-wrap: wrap; gap: 8px; align-items: center; }
  input, select, button { background: #0f1115; color: #e6e8ee; border: 1px solid #303746; border-radius: 7px; padding: 7px 10px; font-size: 13px; }
  button { background: #2563eb; border-color: #2563eb; font-weight: 600; cursor: pointer; }
  button.secondary { background: #232834; border-color: #343c4d; }
  button.danger { background: #7f1d1d; border-color: #991b1b; }
  table { width: 100%; border-collapse: collapse; font-size: 13px; }
  th, td { text-align: left; padding: 8px; border-bottom: 1px solid #232834; vertical-align: middle; }
  th { color: #9aa2b2; font-weight: 600; }
  .muted { color: #8c95a6; font-size: 12px; }
  @media (max-width: 800px) { .grid { grid-template-columns: repeat(2, 1fr); } }
</style>
"""


@router.get("", response_class=HTMLResponse)
@router.get("/", response_class=HTMLResponse)
def dashboard(m: str = "", _: str = Depends(admin_dep)) -> HTMLResponse:
    init_db()
    with rd() as conn:
        users_cnt = conn.execute("SELECT COUNT(*) FROM users").fetchone()[0]
        products_cnt = conn.execute("SELECT COUNT(*) FROM products WHERE is_active=1").fetchone()[0]
        stock_total = conn.execute("SELECT COALESCE(SUM(stock), 0) FROM products").fetchone()[0]
        orders_revenue = conn.execute(
            "SELECT COALESCE(SUM(total_price), 0) FROM orders WHERE status IN ('paid', 'done')"
        ).fetchone()[0]

        categories = conn.execute("SELECT * FROM categories ORDER BY sort_order, id").fetchall()
        products = conn.execute(
            """
            SELECT p.*, c.name AS cat_name
            FROM products p
            LEFT JOIN categories c ON c.id = p.category_id
            ORDER BY p.id DESC
            """
        ).fetchall()
        orders = conn.execute("SELECT * FROM orders ORDER BY id DESC LIMIT 40").fetchall()
        users = conn.execute("SELECT * FROM users ORDER BY user_id DESC LIMIT 30").fetchall()
        settings_rows = conn.execute("SELECT key, value FROM settings").fetchall()
        cfg = {r["key"]: r["value"] for r in settings_rows}

    cat_opts = "".join(
        f'<option value="{c["id"]}">{_esc(c["name"])}</option>' for c in categories
    )

    prod_rows = []
    for p in products:
        prod_rows.append(
            f"""
            <tr>
              <td>#{p['id']}</td>
              <td><b>{_esc(p['title'])}</b><div class="muted">{_esc(p['kind'])} · {_esc(p['cat_name'] or 'Без раздела')}</div></td>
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
        order_rows.append(
            f"""
            <tr>
              <td>#{o['id']}</td>
              <td>{_esc(o['user_id'])}</td>
              <td>{_esc(o['item_title'])} <span class="muted">({_esc(o['variant'])})</span> × {o['qty']}</td>
              <td>{_esc(o['total_price'])}</td>
              <td>{_esc(o['delivery_type'])}</td>
              <td><b>{_esc(o['status'])}</b></td>
              <td>
                <form class="row" method="post" action="/admin/order/status">
                  <input type="hidden" name="order_id" value="{o['id']}">
                  <select name="status">
                    <option value="new" {'selected' if o['status']=='new' else ''}>new</option>
                    <option value="paid" {'selected' if o['status']=='paid' else ''}>paid</option>
                    <option value="done" {'selected' if o['status']=='done' else ''}>done</option>
                    <option value="cancelled" {'selected' if o['status']=='cancelled' else ''}>cancelled</option>
                  </select>
                  <button type="submit" class="secondary">Ок</button>
                </form>
              </td>
            </tr>
            """
        )

    user_rows = []
    for u in users:
        user_rows.append(
            f"""
            <tr>
              <td>{_esc(u['user_id'])}</td>
              <td>@{_esc(u['username'])} <span class="muted">{_esc(u['full_name'])}</span></td>
              <td><b>{_esc(u['balance'])}</b></td>
              <td>{'18+ ок' if u['age_verified'] else 'Нет'}</td>
              <td>
                <form class="row" method="post" action="/admin/user/balance">
                  <input type="hidden" name="user_id" value="{u['user_id']}">
                  <input type="number" name="delta" placeholder="+100 / -50" style="width:95px" required>
                  <button type="submit" class="secondary">Баланс</button>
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
  <title>Hub Shop — Админка</title>
  {CSS}
</head>
<body>
<div class="wrap">
  <h1>Hub Shop · Админ-панель</h1>
  <div class="sub">Жидкости, устройства, остатки и заказы</div>
  {msg_html}

  <div class="grid">
    <div class="card"><div class="stat-lbl">Клиентов</div><div class="stat-num">{users_cnt}</div></div>
    <div class="card"><div class="stat-lbl">Активных позиций</div><div class="stat-num">{products_cnt}</div></div>
    <div class="card"><div class="stat-lbl">Всего на складе</div><div class="stat-num">{stock_total} шт.</div></div>
    <div class="card"><div class="stat-lbl">Оборот (paid/done)</div><div class="stat-num">{orders_revenue}</div></div>
  </div>

  <div class="card">
    <h2>Добавить позицию (вариант через | создаст несколько позиций сразу)</h2>
    <form class="row" method="post" action="/admin/product/add">
      <select name="category_id">{cat_opts}</select>
      <select name="kind">
        <option value="liquid">Жидкость</option>
        <option value="vape">Вейп / Мод</option>
        <option value="pod">POD-система</option>
        <option value="coil">Испаритель / Картридж</option>
      </select>
      <input type="text" name="title" placeholder="Название (например, Chaser Lux)" required>
      <input type="text" name="variant" placeholder="Варианты: 20mg Яблоко | 50mg Мята">
      <input type="number" name="price" placeholder="Цена" min="0" required style="width:95px">
      <input type="number" name="stock" placeholder="Остаток" value="10" min="0" style="width:90px">
      <button type="submit">Добавить</button>
    </form>
  </div>

  <div class="card">
    <h2>Каталог и остатки</h2>
    <table>
      <thead>
        <tr>
          <th>ID</th><th>Товар</th><th>Вариант</th><th>Цена</th><th>Сток</th><th>Статус</th><th>Склад</th><th>Действия</th>
        </tr>
      </thead>
      <tbody>{''.join(prod_rows) or '<tr><td colspan="8" class="muted">Товаров пока нет</td></tr>'}</tbody>
    </table>
  </div>

  <div class="card">
    <h2>Заказы</h2>
    <table>
      <thead>
        <tr><th>ID</th><th>User ID</th><th>Позиция</th><th>Сумма</th><th>Получение</th><th>Статус</th><th>Сменить</th></tr>
      </thead>
      <tbody>{''.join(order_rows) or '<tr><td colspan="7" class="muted">Заказов пока нет</td></tr>'}</tbody>
    </table>
  </div>

  <div class="card">
    <h2>Клиенты и баланс</h2>
    <form class="row" method="post" action="/admin/user/upsert" style="margin-bottom:10px">
      <input type="number" name="user_id" placeholder="Telegram ID" required style="width:140px">
      <input type="text" name="username" placeholder="username">
      <input type="number" name="balance" value="0" style="width:100px">
      <label class="muted"><input type="checkbox" name="age_verified" value="1" checked> 18+ подтверждён</label>
      <button type="submit" class="secondary">Сохранить клиента</button>
    </form>
    <table>
      <thead>
        <tr><th>ID</th><th>Клиент</th><th>Баланс</th><th>18+</th><th>Корректировка</th></tr>
      </thead>
      <tbody>{''.join(user_rows) or '<tr><td colspan="5" class="muted">Клиентов пока нет</td></tr>'}</tbody>
    </table>
  </div>

  <div class="card">
    <h2>Настройки магазина</h2>
    <form class="row" method="post" action="/admin/settings">
      <input type="text" name="manager_contact" value="{_esc(cfg.get('manager_contact', ''))}" placeholder="Контакт менеджера" style="width:220px">
      <input type="text" name="shop_note" value="{_esc(cfg.get('shop_note', ''))}" placeholder="Примечание в шопе" style="width:380px">
      <button type="submit">Сохранить</button>
    </form>
  </div>
</div>
</body>
</html>
"""
    return HTMLResponse(content=html_doc)


@router.post("/product/add")
def add_product(
    request: Request,
    category_id: int = Form(...),
    kind: str = Form("liquid"),
    title: str = Form(...),
    variant: str = Form(""),
    price: int = Form(...),
    stock: int = Form(0),
    _: str = Depends(admin_dep),
) -> RedirectResponse:
    check_same_origin(request)
    added = add_product_record(category_id, kind, title, variant, price, stock)
    if added <= 0:
        return _redir("Укажи название товара")
    return _redir(f"Добавлено позиций: {added}")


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
    if status_val not in {"new", "paid", "done", "cancelled"}:
        return _redir("Некорректный статус")
    with tx() as conn:
        row = conn.execute("SELECT user_id, item_title FROM orders WHERE id=?", (order_id,)).fetchone()
        if not row:
            return _redir("Заказ не найден")
        conn.execute("UPDATE orders SET status=? WHERE id=?", (status_val, order_id))
    notify_user(int(row["user_id"]), f"Статус заказа #{order_id} ({row['item_title']}): {status_val}")
    return _redir(f"Заказ #{order_id} -> {status_val}")


@router.post("/user/upsert")
def upsert_user(
    request: Request,
    user_id: int = Form(...),
    username: str = Form(""),
    balance: int = Form(0),
    age_verified: int = Form(0),
    _: str = Depends(admin_dep),
) -> RedirectResponse:
    check_same_origin(request)
    with tx() as conn:
        conn.execute(
            """
            INSERT INTO users (user_id, username, balance, age_verified)
            VALUES (?, ?, ?, ?)
            ON CONFLICT(user_id) DO UPDATE SET
                username=excluded.username,
                balance=excluded.balance,
                age_verified=excluded.age_verified
            """,
            (user_id, username.lstrip("@").strip(), balance, 1 if age_verified else 0),
        )
    return _redir(f"Клиент {user_id} сохранён")


@router.post("/user/balance")
def change_balance(
    request: Request,
    user_id: int = Form(...),
    delta: int = Form(...),
    _: str = Depends(admin_dep),
) -> RedirectResponse:
    check_same_origin(request)
    with tx() as conn:
        conn.execute(
            """
            INSERT INTO users (user_id, balance) VALUES (?, ?)
            ON CONFLICT(user_id) DO UPDATE SET balance = balance + excluded.balance
            """,
            (user_id, delta),
        )
    return _redir(f"Баланс {user_id} изменён на {delta}")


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
