import hashlib
import sys
from datetime import date
from typing import Annotated, Literal

import pymysql
from fastapi import Header, Query
from fastapi.concurrency import run_in_threadpool
from pydantic import Field

from ..common import Admin, Currency, Internal, Model, Name, PositiveMoney, User, database, execute, many, money, owned, peer, require, rows, service

app = service("ledger", """
CREATE TABLE IF NOT EXISTS wallets (
 id INTEGER PRIMARY KEY AUTO_INCREMENT, user_id INTEGER NOT NULL, name VARCHAR(120) NOT NULL,
 currency CHAR(3) NOT NULL, active INTEGER NOT NULL DEFAULT 1,
 INDEX idx_wallets_user (user_id)
);
CREATE TABLE IF NOT EXISTS categories (
 id INTEGER PRIMARY KEY AUTO_INCREMENT, user_id INTEGER NOT NULL, name VARCHAR(120) NOT NULL,
 kind VARCHAR(12) NOT NULL CHECK(kind IN ('income','expense')), active INTEGER NOT NULL DEFAULT 1,
 INDEX idx_categories_user (user_id)
);
CREATE TABLE IF NOT EXISTS category_defaults (
 user_id INTEGER PRIMARY KEY
);
CREATE TABLE IF NOT EXISTS transactions (
 id INTEGER PRIMARY KEY AUTO_INCREMENT, user_id INTEGER NOT NULL, wallet_id INTEGER NOT NULL,
 category_id INTEGER, kind VARCHAR(12) NOT NULL,
 amount_minor BIGINT NOT NULL, currency CHAR(3) NOT NULL, occurred_on DATE NOT NULL,
 note VARCHAR(500) NOT NULL, reversal_of INTEGER UNIQUE,
 request_key VARCHAR(100), request_hash CHAR(64), UNIQUE(user_id,request_key),
 INDEX idx_tx_user_date (user_id, occurred_on),
 FOREIGN KEY(wallet_id) REFERENCES wallets(id), FOREIGN KEY(category_id) REFERENCES categories(id),
 FOREIGN KEY(reversal_of) REFERENCES transactions(id)
);
CREATE TABLE IF NOT EXISTS entries (
 id INTEGER PRIMARY KEY AUTO_INCREMENT, transaction_id INTEGER NOT NULL,
 wallet_id INTEGER NOT NULL, delta_minor BIGINT NOT NULL,
 INDEX idx_entries_wallet (wallet_id),
 FOREIGN KEY(transaction_id) REFERENCES transactions(id), FOREIGN KEY(wallet_id) REFERENCES wallets(id)
);
CREATE TABLE IF NOT EXISTS pending_events (
 id INTEGER PRIMARY KEY AUTO_INCREMENT, user_id INTEGER NOT NULL, sent INTEGER NOT NULL DEFAULT 0,
 attempts INTEGER NOT NULL DEFAULT 0,
 next_try_at DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP,
 last_error VARCHAR(300) NOT NULL DEFAULT '',
 INDEX idx_pending_sent (sent, next_try_at, id)
);
""", {
    "Ví tiền": "SELECT * FROM wallets ORDER BY id DESC LIMIT 200",
    "Danh mục": "SELECT * FROM categories ORDER BY id DESC LIMIT 200",
    "Giao dịch": "SELECT id,user_id,wallet_id,category_id,kind,amount_minor,currency,occurred_on,note,reversal_of FROM transactions ORDER BY id DESC LIMIT 200",
    "Sự kiện chờ": "SELECT id,user_id,sent,attempts,next_try_at,last_error FROM pending_events ORDER BY id DESC LIMIT 200",
}, [
    {"label": "Tạo ví tiền", "method": "POST", "path": "/wallets", "body": {"name": "Tiền mặt", "currency": "VND"}},
    {"label": "Tạo danh mục", "method": "POST", "path": "/categories", "body": {"name": "Ăn uống", "kind": "expense"}},
    {"label": "Ghi thu hoặc chi", "method": "POST", "path": "/transactions", "body": {"wallet_id": 1, "category_id": 1, "kind": "expense", "amount": "50000", "occurred_on": "2026-10-05", "note": "Ăn trưa"}},
    {"label": "Chuyển tiền cùng tiền tệ", "method": "POST", "path": "/transfers", "body": {"from_wallet": 1, "to_wallet": 2, "amount": "100000", "occurred_on": "2026-10-05"}},
    {"label": "Xem số dư ví", "method": "GET", "path": "/wallets", "body": None},
    {"label": "Đổi tên hoặc ngừng dùng ví", "method": "PATCH", "path": "/wallets/{id}", "body": {"name": "Ví chính", "active": True}},
    {"label": "Đổi tên hoặc ngừng dùng danh mục", "method": "PATCH", "path": "/categories/{id}", "body": {"name": "Ăn uống", "active": True}},
    {"label": "Hủy và hoàn lại giao dịch", "method": "POST", "path": "/transactions/{id}/reverse", "body": None},
    {"label": "Điều chỉnh giao dịch", "method": "POST", "path": "/transactions/{id}/adjust", "body": {"wallet_id": 1, "category_id": 1, "kind": "expense", "amount": "40000", "occurred_on": "2026-10-05", "note": "Sửa số tiền"}},
    {"label": "Thử lại sự kiện lỗi", "method": "POST", "path": "/admin/pending-events/{id}/retry", "body": None},
])


MAX_DISPATCH_ATTEMPTS = 5
DISPATCH_LOCK_NAME = "ledger_dispatch"


def migrate_pending_events():
    with database("ledger") as db:
        columns = {
            row["COLUMN_NAME"]
            for row in rows(
                db,
                "SELECT COLUMN_NAME FROM information_schema.COLUMNS "
                "WHERE TABLE_SCHEMA=DATABASE() AND TABLE_NAME='pending_events'",
            )
        }
        if "attempts" not in columns:
            execute(db, "ALTER TABLE pending_events ADD COLUMN attempts INTEGER NOT NULL DEFAULT 0")
        if "next_try_at" not in columns:
            execute(
                db,
                "ALTER TABLE pending_events ADD COLUMN next_try_at DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP",
            )
        index_rows = rows(
            db,
            "SELECT INDEX_NAME, COLUMN_NAME FROM information_schema.STATISTICS "
            "WHERE TABLE_SCHEMA=DATABASE() AND TABLE_NAME='pending_events' "
            "ORDER BY INDEX_NAME, SEQ_IN_INDEX",
        )
        indexes: dict[str, list[str]] = {}
        for row in index_rows:
            indexes.setdefault(row["INDEX_NAME"], []).append(row["COLUMN_NAME"])
        if ["sent", "next_try_at", "id"] not in indexes.values():
            if "idx_pending_sent" in indexes:
                execute(db, "ALTER TABLE pending_events DROP INDEX idx_pending_sent")
            execute(db, "ALTER TABLE pending_events ADD INDEX idx_pending_sent (sent, next_try_at, id)")


app.state.on_migrate = migrate_pending_events


DEFAULT_EXPENSE_CATEGORIES = (
    "Ăn uống",
    "Chi tiêu hàng ngày",
    "Quần áo",
    "Mỹ phẩm",
    "Phí giao lưu",
    "Y tế",
    "Giáo dục",
    "Tiền điện",
    "Đi lại",
    "Phí liên lạc",
    "Tiền nhà",
)


class Wallet(Model):
    name: Name
    currency: Literal["VND"] = "VND"


class Category(Model):
    name: Name
    kind: Literal["income", "expense"]


class Rename(Model):
    name: Name
    active: bool = True


class Transaction(Model):
    wallet_id: Annotated[int, Field(gt=0)]
    category_id: Annotated[int, Field(gt=0)]
    kind: Literal["income", "expense"]
    amount: PositiveMoney
    occurred_on: date
    note: Annotated[str, Field(max_length=500)] = ""


class Transfer(Model):
    from_wallet: Annotated[int, Field(gt=0)]
    to_wallet: Annotated[int, Field(gt=0)]
    amount: PositiveMoney
    # Chỉ nhập khi hai ví khác tiền tệ: số tiền thực nhận bằng tiền của ví đích.
    received_amount: PositiveMoney | None = None
    occurred_on: date


class WalletCreatedOut(Model):
    id: int
    name: str
    currency: str


class WalletOut(Model):
    id: int
    user_id: int
    name: str
    currency: str
    active: int
    balance_minor: int


class CategoryCreatedOut(Model):
    id: int
    name: str
    kind: Literal["income", "expense"]


class CategoryOut(Model):
    id: int
    user_id: int
    name: str
    kind: Literal["income", "expense"]
    active: int


class RenamedOut(Model):
    id: int
    name: str
    active: bool


class TransactionCreatedOut(Model):
    id: int
    amount_minor: int
    currency: str


class ReverseOut(Model):
    reversal_id: int


class AdjustOut(Model):
    reversal_id: int
    replacement: TransactionCreatedOut


class TransferOut(Model):
    id: int
    amount_minor: int
    received_minor: int
    received_currency: str


class TransactionOut(Model):
    id: int
    wallet_id: int
    category_id: int | None
    kind: Literal["income", "expense", "transfer"]
    amount_minor: int
    currency: str
    occurred_on: date
    note: str
    reversal_of: int | None


class DispatchOut(Model):
    processed: int


class ExpenseTotalOut(Model):
    category_id: int | None
    currency: str
    total_minor: int


class PendingEventRetryOut(Model):
    id: int
    attempts: int
    retried: bool


@app.post("/wallets", status_code=201, response_model=WalletCreatedOut)
def create_wallet(payload: Wallet, current: User):
    with database("ledger") as db:
        row = execute(db, "INSERT INTO wallets(user_id,name,currency) VALUES(%s,%s,%s)", (
            current["id"], payload.name, payload.currency))
        return {"id": row.lastrowid, **payload.model_dump()}


@app.get("/wallets", response_model=list[WalletOut])
def wallets(current: User):
    with database("ledger") as db:
        return rows(db, "SELECT w.*,COALESCE(SUM(e.delta_minor),0) AS balance_minor "
                    "FROM wallets w LEFT JOIN entries e ON e.wallet_id=w.id "
                    "WHERE w.user_id=%s GROUP BY w.id", (current["id"],))


@app.post("/categories", status_code=201, response_model=CategoryCreatedOut)
def create_category(payload: Category, current: User):
    with database("ledger") as db:
        row = execute(db, "INSERT INTO categories(user_id,name,kind) VALUES(%s,%s,%s)", (
            current["id"], payload.name, payload.kind))
        return {"id": row.lastrowid, **payload.model_dump()}


@app.get("/categories", response_model=list[CategoryOut])
def categories(current: User):
    with database("ledger") as db:
        first_visit = execute(db, "INSERT IGNORE INTO category_defaults(user_id) VALUES(%s)", (current["id"],))
        if first_visit.rowcount:
            existing = {row["name"].strip().casefold() for row in rows(
                db, "SELECT name FROM categories WHERE user_id=%s AND kind='expense'", (current["id"],))}
            missing = [(current["id"], name, "expense") for name in DEFAULT_EXPENSE_CATEGORIES
                       if name.casefold() not in existing]
            if missing:
                many(db, "INSERT INTO categories(user_id,name,kind) VALUES(%s,%s,%s)", missing)
        return rows(db, "SELECT * FROM categories WHERE user_id=%s ORDER BY id", (current["id"],))


def rename(table, record_id, payload, current):
    with database("ledger") as db:
        owned(db, table, record_id, current["id"])
        execute(db, f"UPDATE {table} SET name=%s,active=%s WHERE id=%s", (
            payload.name, int(payload.active), record_id))
    return {"id": record_id, **payload.model_dump()}


@app.patch("/wallets/{record_id}", response_model=RenamedOut)
def rename_wallet(record_id: int, payload: Rename, current: User):
    return rename("wallets", record_id, payload, current)


@app.patch("/categories/{record_id}", response_model=RenamedOut)
def rename_category(record_id: int, payload: Rename, current: User):
    return rename("categories", record_id, payload, current)


def insert_transaction(db, current_id, payload, key=None, request_hash=None):
    wallet = owned(db, "wallets", payload.wallet_id, current_id)
    category = owned(db, "categories", payload.category_id, current_id)
    require(wallet["active"] and category["active"], "Ví hoặc danh mục đã ngừng dùng")
    require(category["kind"] == payload.kind, "Loại danh mục không khớp giao dịch")
    amount = money(payload.amount, wallet["currency"])
    cursor = execute(db, "INSERT INTO transactions(user_id,wallet_id,category_id,kind,amount_minor,currency,occurred_on,note,request_key,request_hash) VALUES(%s,%s,%s,%s,%s,%s,%s,%s,%s,%s)", (
        current_id, wallet["id"], category["id"], payload.kind, amount, wallet["currency"],
        payload.occurred_on.isoformat(), payload.note, key, request_hash))
    execute(db, "INSERT INTO entries(transaction_id,wallet_id,delta_minor) VALUES(%s,%s,%s)", (
        cursor.lastrowid, wallet["id"], amount if payload.kind == "income" else -amount))
    execute(db, "INSERT INTO pending_events(user_id) VALUES(%s)", (current_id,))
    return {"id": cursor.lastrowid, "amount_minor": amount, "currency": wallet["currency"]}


@app.post("/transactions", status_code=201, response_model=TransactionCreatedOut)
def create_transaction(payload: Transaction, current: User,
                       idempotency_key: Annotated[str | None, Header(max_length=100, min_length=1)] = None):
    digest = hashlib.sha256(payload.model_dump_json().encode()).hexdigest()
    with database("ledger") as db:
        execute(db, "START TRANSACTION")
        if idempotency_key:
            previous = execute(db, "SELECT * FROM transactions WHERE user_id=%s AND request_key=%s", (
                current["id"], idempotency_key)).fetchone()
            if previous:
                require(previous["request_hash"] == digest, "Khóa chống trùng đã dùng cho dữ liệu khác", 409)
                return {"id": previous["id"], "amount_minor": previous["amount_minor"], "currency": previous["currency"]}
        try:
            return insert_transaction(db, current["id"], payload, idempotency_key, digest)
        except pymysql.IntegrityError:
            if not idempotency_key:
                raise
            db.rollback()
            execute(db, "START TRANSACTION")
            previous = execute(db, "SELECT * FROM transactions WHERE user_id=%s AND request_key=%s", (
                current["id"], idempotency_key)).fetchone()
            if not previous:
                raise
            require(previous["request_hash"] == digest, "Khóa chống trùng đã dùng cho dữ liệu khác", 409)
            return {"id": previous["id"], "amount_minor": previous["amount_minor"], "currency": previous["currency"]}


def reverse_in_db(db, transaction_id, current_id):
    original = owned(db, "transactions", transaction_id, current_id)
    require(original["kind"] in ("income", "expense") and original["reversal_of"] is None,
            "Chỉ hủy giao dịch thu/chi gốc")
    require(not execute(db, "SELECT id FROM transactions WHERE reversal_of=%s", (transaction_id,)).fetchone(),
            "Giao dịch đã được hủy hoặc điều chỉnh", 409)
    cursor = execute(db, "INSERT INTO transactions(user_id,wallet_id,category_id,kind,amount_minor,currency,occurred_on,note,reversal_of) VALUES(%s,%s,%s,%s,%s,%s,%s,%s,%s)", (
        current_id, original["wallet_id"], original["category_id"], original["kind"],
        -original["amount_minor"], original["currency"], original["occurred_on"], "Đảo giao dịch", transaction_id))
    for entry in execute(db, "SELECT * FROM entries WHERE transaction_id=%s", (transaction_id,)).fetchall():
        execute(db, "INSERT INTO entries(transaction_id,wallet_id,delta_minor) VALUES(%s,%s,%s)", (
            cursor.lastrowid, entry["wallet_id"], -entry["delta_minor"]))
    execute(db, "INSERT INTO pending_events(user_id) VALUES(%s)", (current_id,))
    return cursor.lastrowid


@app.post("/transactions/{transaction_id}/reverse", response_model=ReverseOut)
def reverse(transaction_id: int, current: User):
    with database("ledger") as db:
        execute(db, "START TRANSACTION")
        return {"reversal_id": reverse_in_db(db, transaction_id, current["id"])}


@app.post("/transactions/{transaction_id}/adjust", response_model=AdjustOut)
def adjust(transaction_id: int, payload: Transaction, current: User):
    with database("ledger") as db:
        execute(db, "START TRANSACTION")
        reversal_id = reverse_in_db(db, transaction_id, current["id"])
        return {"reversal_id": reversal_id, "replacement": insert_transaction(db, current["id"], payload)}


@app.post("/transfers", status_code=201, response_model=TransferOut)
def transfer(payload: Transfer, current: User):
    with database("ledger") as db:
        execute(db, "START TRANSACTION")
        source = owned(db, "wallets", payload.from_wallet, current["id"])
        target = owned(db, "wallets", payload.to_wallet, current["id"])
        require(source["id"] != target["id"], "Hai ví phải khác nhau")
        require(source["active"] and target["active"], "Ví đã ngừng dùng")
        same_currency = source["currency"] == target["currency"]
        require(same_currency or payload.received_amount is not None, "Ví khác tiền tệ cần nhập số tiền thực nhận")
        require(not same_currency or payload.received_amount is None, "Ví cùng tiền tệ không cần số tiền thực nhận")
        amount = money(payload.amount, source["currency"])
        received = amount if same_currency else money(payload.received_amount, target["currency"])
        note = "Chuyển giữa ví" if same_currency else f"Chuyển {source['currency']} sang {target['currency']}"
        cursor = execute(db, "INSERT INTO transactions(user_id,wallet_id,kind,amount_minor,currency,occurred_on,note) VALUES(%s,%s,%s,%s,%s,%s,%s)", (
            current["id"], source["id"], "transfer", amount, source["currency"], payload.occurred_on.isoformat(), note))
        many(db, "INSERT INTO entries(transaction_id,wallet_id,delta_minor) VALUES(%s,%s,%s)", (
            (cursor.lastrowid, source["id"], -amount), (cursor.lastrowid, target["id"], received)))
        return {"id": cursor.lastrowid, "amount_minor": amount, "received_minor": received, "received_currency": target["currency"]}


def transaction_list(user_id, start, end, limit, offset):
    require(start <= end, "Khoảng thời gian không hợp lệ")
    with database("ledger") as db:
        return rows(db, "SELECT id,wallet_id,category_id,kind,amount_minor,currency,occurred_on,note,reversal_of FROM transactions "
                    "WHERE user_id=%s AND occurred_on>=%s AND occurred_on<=%s ORDER BY occurred_on,id LIMIT %s OFFSET %s", (
                        user_id, start.isoformat(), end.isoformat(), limit, offset))


@app.get("/transactions", response_model=list[TransactionOut])
def transactions(current: User, start: date = date(2000, 1, 1), end: date = date(2100, 1, 1),
                 limit: int = Query(100, ge=1, le=500), offset: int = Query(0, ge=0)):
    return transaction_list(current["id"], start, end, limit, offset)


@app.get("/internal/transactions/{user_id}", response_model=list[TransactionOut])
def internal_transactions(user_id: int, access: Internal, start: date = date(2000, 1, 1),
                          end: date = date(2100, 1, 1), offset: int = Query(0, ge=0)):
    return transaction_list(user_id, start, end, 500, offset)


@app.get("/internal/expense-totals/{user_id}", response_model=list[ExpenseTotalOut])
def internal_expense_totals(user_id: int, access: Internal, start: date = date(2000, 1, 1),
                            end: date = date(2100, 1, 1)):
    require(start <= end, "Khoảng thời gian không hợp lệ")
    with database("ledger") as db:
        return [
            {
                "category_id": row["category_id"],
                "currency": row["currency"],
                "total_minor": int(row["total_minor"]),
            }
            for row in rows(
                db,
                "SELECT category_id,currency,COALESCE(SUM(amount_minor),0) AS total_minor "
                "FROM transactions "
                "WHERE user_id=%s AND kind='expense' AND occurred_on>=%s AND occurred_on<=%s "
                "GROUP BY category_id,currency",
                (user_id, start.isoformat(), end.isoformat()),
            )
        ]


@app.post("/admin/pending-events/{event_id}/retry", response_model=PendingEventRetryOut)
def retry_pending_event(event_id: int, current: Admin):
    with database("ledger") as db:
        row = execute(db, "SELECT id,sent FROM pending_events WHERE id=%s FOR UPDATE", (event_id,)).fetchone()
        require(row is not None, "Không tìm thấy sự kiện", 404)
        require(row["sent"] == 0, "Sự kiện đã được gửi", 409)
        execute(
            db,
            "UPDATE pending_events SET attempts=0,next_try_at=NOW(),last_error='' WHERE id=%s",
            (event_id,),
        )
    return {"id": event_id, "attempts": 0, "retried": True}


def _acquire_dispatch_lock():
    ctx = database("ledger")
    db = ctx.__enter__()
    try:
        row = execute(db, "SELECT GET_LOCK(%s, 0) AS locked", (DISPATCH_LOCK_NAME,)).fetchone()
        if not row or row.get("locked") != 1:
            ctx.__exit__(None, None, None)
            return None
        return ctx, db
    except BaseException:
        ctx.__exit__(*sys.exc_info())
        raise


def _release_dispatch_lock(lock_handle):
    ctx, db = lock_handle
    try:
        try:
            execute(db, "SELECT RELEASE_LOCK(%s)", (DISPATCH_LOCK_NAME,))
        finally:
            ctx.__exit__(None, None, None)
    except pymysql.MySQLError:
        pass


def _load_events():
    with database("ledger") as db:
        return rows(
            db,
            "SELECT id,user_id FROM pending_events "
            "WHERE sent=0 AND attempts<%s AND next_try_at<=NOW() "
            "ORDER BY id LIMIT 30",
            (MAX_DISPATCH_ATTEMPTS,),
        )


def _mark_sent(ids):
    if not ids:
        return
    with database("ledger") as db:
        many(
            db,
            "UPDATE pending_events SET sent=1,last_error='' WHERE id=%s",
            [(event_id,) for event_id in ids],
        )


def _mark_failed(ids, err):
    if not ids:
        return
    bounded = str(err)[:300]
    with database("ledger") as db:
        many(
            db,
            "UPDATE pending_events "
            "SET attempts=attempts+1,"
            "next_try_at=DATE_ADD(NOW(), INTERVAL (30 * CAST(POW(2, LEAST(attempts, 10)) AS UNSIGNED)) SECOND),"
            "last_error=%s "
            "WHERE id=%s",
            [(bounded, event_id) for event_id in ids],
        )


@app.post("/internal/dispatch", response_model=DispatchOut)
async def dispatch(access: Internal):
    lock_handle = await run_in_threadpool(_acquire_dispatch_lock)
    if lock_handle is None:
        return {"processed": 0}
    try:
        events = await run_in_threadpool(_load_events)
        events_by_user = {}
        for event in events:
            events_by_user.setdefault(event["user_id"], []).append(event["id"])

        for user_id, event_ids in events_by_user.items():
            try:
                await peer("planning", "POST", f"/internal/evaluate/{user_id}")
                await run_in_threadpool(_mark_sent, event_ids)
            except Exception as error:
                await run_in_threadpool(_mark_failed, event_ids, str(error)[:300])
        return {"processed": len(events)}
    finally:
        await run_in_threadpool(_release_dispatch_lock, lock_handle)
