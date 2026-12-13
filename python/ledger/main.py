"""Ledger Service: sổ quỹ công ty.

Mỗi quỹ (tiền mặt, ngân hàng, phúc lợi, dự phòng...) có số dư bằng tổng các bút toán.
Chỉ kế toán (và admin) được ghi sổ; giám đốc chỉ xem. Phiếu chi gắn với phòng ban để
Planning tính ngân sách. Outbox (pending_events) và Idempotency-Key được giữ nguyên.
"""

import hashlib
from datetime import date
from typing import Annotated, Literal

from fastapi import Header, Query
from pydantic import Field

from ..common import (
    FINANCE_ROLES,
    Accountant,
    Finance,
    Internal,
    Model,
    Name,
    PositiveMoney,
    User,
    database,
    execute,
    many,
    money,
    peer,
    require,
    rows,
    service,
)

app = service("ledger", """
CREATE TABLE IF NOT EXISTS funds (
 id INTEGER PRIMARY KEY AUTO_INCREMENT, name VARCHAR(120) NOT NULL UNIQUE,
 kind VARCHAR(12) NOT NULL DEFAULT 'cash', currency CHAR(3) NOT NULL,
 description VARCHAR(300) NOT NULL DEFAULT '', active INTEGER NOT NULL DEFAULT 1,
 created_by INTEGER NOT NULL
);
CREATE TABLE IF NOT EXISTS categories (
 id INTEGER PRIMARY KEY AUTO_INCREMENT, code VARCHAR(30) NULL UNIQUE, name VARCHAR(120) NOT NULL,
 kind VARCHAR(12) NOT NULL CHECK(kind IN ('income','expense')), active INTEGER NOT NULL DEFAULT 1,
 UNIQUE(name, kind)
);
CREATE TABLE IF NOT EXISTS transactions (
 id INTEGER PRIMARY KEY AUTO_INCREMENT, created_by INTEGER NOT NULL, fund_id INTEGER NOT NULL,
 category_id INTEGER, department_id INTEGER NULL, kind VARCHAR(12) NOT NULL,
 amount_minor BIGINT NOT NULL, currency CHAR(3) NOT NULL, occurred_on DATE NOT NULL,
 note VARCHAR(500) NOT NULL, reference VARCHAR(60) NOT NULL DEFAULT '', reversal_of INTEGER UNIQUE,
 request_key VARCHAR(100) UNIQUE, request_hash CHAR(64),
 INDEX idx_tx_date (occurred_on), INDEX idx_tx_dept_date (department_id, occurred_on),
 FOREIGN KEY(fund_id) REFERENCES funds(id), FOREIGN KEY(category_id) REFERENCES categories(id),
 FOREIGN KEY(reversal_of) REFERENCES transactions(id)
);
CREATE TABLE IF NOT EXISTS entries (
 id INTEGER PRIMARY KEY AUTO_INCREMENT, transaction_id INTEGER NOT NULL,
 fund_id INTEGER NOT NULL, delta_minor BIGINT NOT NULL,
 INDEX idx_entries_fund (fund_id),
 FOREIGN KEY(transaction_id) REFERENCES transactions(id), FOREIGN KEY(fund_id) REFERENCES funds(id)
);
CREATE TABLE IF NOT EXISTS pending_events (
 id INTEGER PRIMARY KEY AUTO_INCREMENT, department_id INTEGER NOT NULL, sent INTEGER NOT NULL DEFAULT 0,
 last_error VARCHAR(300) NOT NULL DEFAULT '',
 INDEX idx_pending_sent (sent, id)
);
""", {
    "Quỹ": "SELECT * FROM funds ORDER BY id DESC LIMIT 200",
    "Khoản mục": "SELECT * FROM categories ORDER BY id DESC LIMIT 200",
    "Phiếu thu/chi": "SELECT id,created_by,fund_id,category_id,department_id,kind,amount_minor,currency,occurred_on,note,reference,reversal_of FROM transactions ORDER BY id DESC LIMIT 200",
    "Outbox chờ gửi": "SELECT * FROM pending_events ORDER BY id DESC LIMIT 200",
}, [
    {"label": "Tạo quỹ", "method": "POST", "path": "/funds", "body": {"name": "Quỹ phúc lợi", "kind": "welfare", "currency": "VND", "description": "Chi hiếu hỷ, du lịch"}},
    {"label": "Xem số dư các quỹ", "method": "GET", "path": "/funds", "body": None},
    {"label": "Tạo khoản mục thu/chi", "method": "POST", "path": "/categories", "body": {"name": "Tiếp khách", "kind": "expense"}},
    {"label": "Lập phiếu thu hoặc chi", "method": "POST", "path": "/transactions", "body": {"fund_id": 1, "category_id": 5, "department_id": 3, "kind": "expense", "amount": "1500000", "occurred_on": "2026-12-05", "note": "Mua văn phòng phẩm"}},
    {"label": "Điều chuyển giữa hai quỹ", "method": "POST", "path": "/transfers", "body": {"from_fund": 2, "to_fund": 1, "amount": "20000000", "occurred_on": "2026-12-05", "note": "Rút tiền nhập quỹ tiền mặt"}},
    {"label": "Đổi tên hoặc ngừng dùng quỹ", "method": "PATCH", "path": "/funds/{id}", "body": {"name": "Quỹ tiền mặt", "active": True}},
    {"label": "Đổi tên hoặc ngừng dùng khoản mục", "method": "PATCH", "path": "/categories/{id}", "body": {"name": "Tiếp khách", "active": True}},
    {"label": "Hủy phiếu (bút toán đảo)", "method": "POST", "path": "/transactions/{id}/reverse", "body": None},
    {"label": "Điều chỉnh phiếu", "method": "POST", "path": "/transactions/{id}/adjust", "body": {"fund_id": 1, "category_id": 5, "department_id": 3, "kind": "expense", "amount": "1200000", "occurred_on": "2026-12-05", "note": "Sửa số tiền"}},
])

FUND_KINDS = ("cash", "bank", "welfare", "reserve", "other")
# Bộ phận tài chính (kế toán, kế toán trưởng, giám đốc, admin) xem số dư và sổ quỹ; chỉ kế toán ghi sổ.
BOOK_READERS = FINANCE_ROLES
DEFAULT_FUNDS = (
    ("Quỹ tiền mặt", "cash", "Tiền mặt tại két công ty"),
    ("Tài khoản ngân hàng", "bank", "Tài khoản thanh toán chính"),
    ("Quỹ phúc lợi", "welfare", "Hiếu hỷ, du lịch, khen thưởng"),
    ("Quỹ dự phòng", "reserve", "Dự phòng rủi ro tài chính"),
)
# (mã, tên, loại). Mã dùng để service khác tìm khoản mục mà không phụ thuộc id.
DEFAULT_CATEGORIES = (
    ("REVENUE", "Doanh thu bán hàng", "income"),
    ("CAPITAL", "Góp vốn chủ sở hữu", "income"),
    ("OTHER_INCOME", "Thu khác", "income"),
    ("TRAVEL", "Công tác phí", "expense"),
    ("PURCHASE", "Mua sắm", "expense"),
    ("ENTERTAIN", "Tiếp khách", "expense"),
    ("SALARY", "Lương và phụ cấp", "expense"),
    ("RENT", "Thuê văn phòng", "expense"),
    ("UTILITIES", "Điện, nước, internet", "expense"),
    ("SUPPLIES", "Văn phòng phẩm", "expense"),
    ("MARKETING", "Marketing", "expense"),
    ("SOFTWARE", "Phần mềm và thiết bị", "expense"),
    ("INSURANCE", "Bảo hiểm", "expense"),
    ("OTHER_EXPENSE", "Chi khác", "expense"),
)


def seed_defaults(db, current_id):
    """Lần đầu dùng hệ thống: tạo sẵn các quỹ và khoản mục cơ bản."""
    # Mã khoản mục là duy nhất nên chạy lại vẫn an toàn và bổ sung khoản mục mới cho database cũ.
    many(db, "INSERT IGNORE INTO categories(code,name,kind) VALUES(%s,%s,%s)", DEFAULT_CATEGORIES)
    if execute(db, "SELECT COUNT(*) AS n FROM funds").fetchone()["n"] == 0:
        many(db, "INSERT IGNORE INTO funds(name,kind,currency,description,created_by) VALUES(%s,%s,'VND',%s,%s)",
             [(name, kind, description, current_id) for name, kind, description in DEFAULT_FUNDS])


class Fund(Model):
    name: Name
    kind: Literal["cash", "bank", "welfare", "reserve", "other"] = "other"
    currency: Literal["VND"] = "VND"
    description: Annotated[str, Field(max_length=300)] = ""


class Category(Model):
    name: Name
    kind: Literal["income", "expense"]


class Rename(Model):
    name: Name
    active: bool = True


class Transaction(Model):
    fund_id: Annotated[int, Field(gt=0)]
    category_id: Annotated[int, Field(gt=0)]
    department_id: Annotated[int, Field(gt=0)] | None = None
    kind: Literal["income", "expense"]
    amount: PositiveMoney
    occurred_on: date
    note: Annotated[str, Field(max_length=500)] = ""
    reference: Annotated[str, Field(max_length=60)] = ""


class Transfer(Model):
    from_fund: Annotated[int, Field(gt=0)]
    to_fund: Annotated[int, Field(gt=0)]
    amount: PositiveMoney
    occurred_on: date
    note: Annotated[str, Field(max_length=500)] = ""


class FundCreatedOut(Model):
    id: int
    name: str
    kind: str
    currency: str
    description: str


class FundOut(Model):
    id: int
    name: str
    kind: str
    currency: str
    description: str
    active: int
    created_by: int
    balance_minor: int


class CategoryCreatedOut(Model):
    id: int
    name: str
    kind: Literal["income", "expense"]


class CategoryOut(Model):
    id: int
    code: str | None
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
    currency: str


class TransactionOut(Model):
    id: int
    created_by: int
    fund_id: int
    category_id: int | None
    department_id: int | None
    kind: Literal["income", "expense", "transfer"]
    amount_minor: int
    currency: str
    occurred_on: date
    note: str
    reference: str
    reversal_of: int | None


class DispatchOut(Model):
    processed: int


def locked(db, table, record_id, label):
    # Tên bảng là hằng số do code truyền vào, không lấy từ request.
    row = execute(db, f"SELECT * FROM {table} WHERE id=%s FOR UPDATE", (record_id,)).fetchone()
    require(row is not None, f"Không tìm thấy {label}", 404)
    return dict(row)


@app.post("/funds", status_code=201, response_model=FundCreatedOut)
def create_fund(payload: Fund, current: Accountant):
    with database("ledger") as db:
        row = execute(db, "INSERT INTO funds(name,kind,currency,description,created_by) VALUES(%s,%s,%s,%s,%s)", (
            payload.name, payload.kind, payload.currency, payload.description, current["id"]))
        return {"id": row.lastrowid, **payload.model_dump()}


@app.get("/funds", response_model=list[FundOut])
def funds(current: User):
    # Mọi nhân viên được thấy danh sách quỹ (để chọn), nhưng chỉ bộ phận tài chính thấy số dư.
    with database("ledger") as db:
        seed_defaults(db, current["id"])
        result = rows(db, "SELECT f.*,COALESCE(SUM(e.delta_minor),0) AS balance_minor "
                      "FROM funds f LEFT JOIN entries e ON e.fund_id=f.id GROUP BY f.id ORDER BY f.id")
    if current["role"] not in BOOK_READERS:
        for item in result:
            item["balance_minor"] = 0
    return result


@app.post("/categories", status_code=201, response_model=CategoryCreatedOut)
def create_category(payload: Category, current: Accountant):
    with database("ledger") as db:
        row = execute(db, "INSERT INTO categories(name,kind) VALUES(%s,%s)", (payload.name, payload.kind))
        return {"id": row.lastrowid, **payload.model_dump()}


@app.get("/categories", response_model=list[CategoryOut])
def categories(current: User):
    with database("ledger") as db:
        seed_defaults(db, current["id"])
        return rows(db, "SELECT * FROM categories ORDER BY kind DESC, id")


@app.get("/internal/categories", response_model=list[CategoryOut])
def internal_categories(access: Internal):
    with database("ledger") as db:
        return rows(db, "SELECT * FROM categories ORDER BY id")


def rename(table, label, record_id, payload):
    with database("ledger") as db:
        locked(db, table, record_id, label)
        execute(db, f"UPDATE {table} SET name=%s,active=%s WHERE id=%s", (
            payload.name, int(payload.active), record_id))
    return {"id": record_id, **payload.model_dump()}


@app.patch("/funds/{record_id}", response_model=RenamedOut)
def rename_fund(record_id: int, payload: Rename, current: Accountant):
    return rename("funds", "quỹ", record_id, payload)


@app.patch("/categories/{record_id}", response_model=RenamedOut)
def rename_category(record_id: int, payload: Rename, current: Accountant):
    return rename("categories", "khoản mục", record_id, payload)


def fund_balance(db, fund_id):
    return int(execute(db, "SELECT COALESCE(SUM(delta_minor),0) AS b FROM entries WHERE fund_id=%s",
                       (fund_id,)).fetchone()["b"])


def insert_transaction(db, current_id, payload, key=None, request_hash=None):
    fund = locked(db, "funds", payload.fund_id, "quỹ")
    category = locked(db, "categories", payload.category_id, "khoản mục")
    require(fund["active"] and category["active"], "Quỹ hoặc khoản mục đã ngừng dùng")
    require(category["kind"] == payload.kind, "Loại khoản mục không khớp phiếu thu/chi")
    require(payload.kind == "income" or payload.department_id is not None, "Phiếu chi phải ghi rõ phòng ban chịu chi phí")
    amount = money(payload.amount, fund["currency"])
    if payload.kind == "expense":
        require(fund_balance(db, fund["id"]) >= amount, f"Số dư {fund['name']} không đủ để chi", 409)
    cursor = execute(db, "INSERT INTO transactions(created_by,fund_id,category_id,department_id,kind,amount_minor,currency,occurred_on,note,reference,request_key,request_hash) VALUES(%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s)", (
        current_id, fund["id"], category["id"], payload.department_id, payload.kind, amount, fund["currency"],
        payload.occurred_on.isoformat(), payload.note, payload.reference, key, request_hash))
    execute(db, "INSERT INTO entries(transaction_id,fund_id,delta_minor) VALUES(%s,%s,%s)", (
        cursor.lastrowid, fund["id"], amount if payload.kind == "income" else -amount))
    # Outbox: cùng transaction DB với phiếu chi, sau đó dispatcher báo Planning kiểm tra ngân sách phòng ban.
    if payload.department_id is not None:
        execute(db, "INSERT INTO pending_events(department_id) VALUES(%s)", (payload.department_id,))
    return {"id": cursor.lastrowid, "amount_minor": amount, "currency": fund["currency"]}


def previous_by_key(db, key, digest):
    previous = execute(db, "SELECT * FROM transactions WHERE request_key=%s", (key,)).fetchone()
    if previous:
        require(previous["request_hash"] == digest, "Khóa chống trùng đã dùng cho dữ liệu khác", 409)
    return previous


@app.post("/transactions", status_code=201, response_model=TransactionCreatedOut)
def create_transaction(payload: Transaction, current: Accountant,
                       idempotency_key: Annotated[str | None, Header(max_length=100, min_length=1)] = None):
    digest = hashlib.sha256(payload.model_dump_json().encode()).hexdigest()
    with database("ledger") as db:
        execute(db, "START TRANSACTION")
        if idempotency_key:
            previous = previous_by_key(db, idempotency_key, digest)
            if previous:
                return {"id": previous["id"], "amount_minor": previous["amount_minor"], "currency": previous["currency"]}
        return insert_transaction(db, current["id"], payload, idempotency_key, digest)


def reverse_in_db(db, transaction_id, current_id, check_balance=True):
    original = locked(db, "transactions", transaction_id, "phiếu")
    require(original["kind"] in ("income", "expense") and original["reversal_of"] is None,
            "Chỉ hủy phiếu thu/chi gốc")
    require(not execute(db, "SELECT id FROM transactions WHERE reversal_of=%s", (transaction_id,)).fetchone(),
            "Phiếu đã được hủy hoặc điều chỉnh", 409)
    # Đảo phiếu thu là rút tiền khỏi quỹ: khóa quỹ và kiểm tra số dư như khi chi, không để quỹ âm.
    entries = execute(db, "SELECT * FROM entries WHERE transaction_id=%s", (transaction_id,)).fetchall()
    for entry in entries if check_balance else ():
        if entry["delta_minor"] > 0:
            fund = locked(db, "funds", entry["fund_id"], "quỹ")
            require(fund_balance(db, fund["id"]) >= entry["delta_minor"],
                    f"Số dư {fund['name']} không đủ để hủy phiếu thu #{transaction_id}", 409)
    cursor = execute(db, "INSERT INTO transactions(created_by,fund_id,category_id,department_id,kind,amount_minor,currency,occurred_on,note,reference,reversal_of) VALUES(%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s)", (
        current_id, original["fund_id"], original["category_id"], original["department_id"], original["kind"],
        -original["amount_minor"], original["currency"], original["occurred_on"], f"Đảo phiếu #{transaction_id}",
        original["reference"], transaction_id))
    for entry in entries:
        execute(db, "INSERT INTO entries(transaction_id,fund_id,delta_minor) VALUES(%s,%s,%s)", (
            cursor.lastrowid, entry["fund_id"], -entry["delta_minor"]))
    if original["department_id"] is not None:
        execute(db, "INSERT INTO pending_events(department_id) VALUES(%s)", (original["department_id"],))
    return cursor.lastrowid


@app.post("/transactions/{transaction_id}/reverse", response_model=ReverseOut)
def reverse(transaction_id: int, current: Accountant):
    with database("ledger") as db:
        execute(db, "START TRANSACTION")
        return {"reversal_id": reverse_in_db(db, transaction_id, current["id"])}


@app.post("/transactions/{transaction_id}/adjust", response_model=AdjustOut)
def adjust(transaction_id: int, payload: Transaction, current: Accountant,
           idempotency_key: Annotated[str | None, Header(max_length=100, min_length=1)] = None):
    """Điều chỉnh = bút toán đảo phiếu cũ + phiếu mới. Có Idempotency-Key để gọi lại an toàn (vd. quyết toán công tác)."""
    digest = hashlib.sha256(f"adjust:{transaction_id}:{payload.model_dump_json()}".encode()).hexdigest()
    with database("ledger") as db:
        execute(db, "START TRANSACTION")
        if idempotency_key:
            previous = previous_by_key(db, idempotency_key, digest)
            if previous:
                reversal = execute(db, "SELECT id FROM transactions WHERE reversal_of=%s", (transaction_id,)).fetchone()
                return {"reversal_id": reversal["id"], "replacement": {
                    "id": previous["id"], "amount_minor": previous["amount_minor"], "currency": previous["currency"]}}
        # Đảo phiếu cũ rồi ghi phiếu mới trong cùng transaction: chỉ cần số dư cuối cùng không âm
        # (vd. sửa phiếu thu 100 triệu thành 90 triệu khi quỹ còn 50 triệu vẫn hợp lệ).
        original_fund = locked(db, "transactions", transaction_id, "phiếu")["fund_id"]
        locked(db, "funds", original_fund, "quỹ")
        reversal_id = reverse_in_db(db, transaction_id, current["id"], check_balance=False)
        replacement = insert_transaction(db, current["id"], payload, idempotency_key, digest)
        for fund_id in {original_fund, payload.fund_id}:
            fund = locked(db, "funds", fund_id, "quỹ")
            require(fund_balance(db, fund_id) >= 0, f"Số dư {fund['name']} không đủ để điều chỉnh phiếu", 409)
        return {"reversal_id": reversal_id, "replacement": replacement}


@app.post("/transfers", status_code=201, response_model=TransferOut)
def transfer(payload: Transfer, current: Accountant):
    with database("ledger") as db:
        execute(db, "START TRANSACTION")
        require(payload.from_fund != payload.to_fund, "Hai quỹ phải khác nhau")
        # Khóa hai quỹ theo thứ tự id: hai lệnh điều chuyển ngược chiều chạy cùng lúc không khóa chéo nhau (deadlock).
        first, second = sorted((payload.from_fund, payload.to_fund))
        found = {first: locked(db, "funds", first, "quỹ"), second: locked(db, "funds", second, "quỹ")}
        source, target = found[payload.from_fund], found[payload.to_fund]
        require(source["active"] and target["active"], "Quỹ đã ngừng dùng")
        require(source["currency"] == target["currency"], "Hai quỹ phải cùng tiền tệ")
        amount = money(payload.amount, source["currency"])
        require(fund_balance(db, source["id"]) >= amount, f"Số dư {source['name']} không đủ để điều chuyển", 409)
        note = payload.note or f"Điều chuyển từ {source['name']} sang {target['name']}"
        cursor = execute(db, "INSERT INTO transactions(created_by,fund_id,kind,amount_minor,currency,occurred_on,note) VALUES(%s,%s,%s,%s,%s,%s,%s)", (
            current["id"], source["id"], "transfer", amount, source["currency"], payload.occurred_on.isoformat(), note))
        many(db, "INSERT INTO entries(transaction_id,fund_id,delta_minor) VALUES(%s,%s,%s)", (
            (cursor.lastrowid, source["id"], -amount), (cursor.lastrowid, target["id"], amount)))
        return {"id": cursor.lastrowid, "amount_minor": amount, "currency": source["currency"]}


def transaction_list(start, end, limit, offset, department_id=None, fund_id=None):
    require(start <= end, "Khoảng thời gian không hợp lệ")
    sql = ("SELECT id,created_by,fund_id,category_id,department_id,kind,amount_minor,currency,occurred_on,note,reference,reversal_of "
           "FROM transactions WHERE occurred_on>=%s AND occurred_on<=%s")
    args = [start.isoformat(), end.isoformat()]
    if department_id is not None:
        sql += " AND department_id=%s"
        args.append(department_id)
    if fund_id is not None:
        sql += " AND fund_id=%s"
        args.append(fund_id)
    with database("ledger") as db:
        return rows(db, sql + " ORDER BY occurred_on,id LIMIT %s OFFSET %s", (*args, limit, offset))


@app.get("/transactions", response_model=list[TransactionOut])
def transactions(current: User, start: date = date(2000, 1, 1), end: date = date(2100, 1, 1),
                 department_id: int | None = None, fund_id: int | None = None,
                 limit: int = Query(100, ge=1, le=500), offset: int = Query(0, ge=0)):
    # Trưởng phòng chỉ xem phiếu chi của phòng mình; nhân viên không xem sổ quỹ.
    if current["role"] == "manager":
        department_id = current["department_id"]
        require(department_id is not None, "Tài khoản chưa thuộc phòng ban", 403)
    else:
        require(current["role"] in BOOK_READERS, "Chỉ bộ phận tài chính xem sổ quỹ", 403)
    return transaction_list(start, end, limit, offset, department_id, fund_id)


@app.get("/internal/transactions", response_model=list[TransactionOut])
def internal_transactions(access: Internal, start: date = date(2000, 1, 1), end: date = date(2100, 1, 1),
                          department_id: int | None = None, offset: int = Query(0, ge=0)):
    return transaction_list(start, end, 500, offset, department_id)


@app.post("/internal/dispatch", response_model=DispatchOut)
async def dispatch(access: Internal):
    """Đọc Outbox và báo Planning đánh giá lại ngân sách của từng phòng ban có phát sinh chi."""
    with database("ledger") as db:
        events = rows(db, "SELECT id,department_id FROM pending_events WHERE sent=0 ORDER BY id LIMIT 30")
    events_by_department = {}
    for event in events:
        events_by_department.setdefault(event["department_id"], []).append(event["id"])

    for department_id, event_ids in events_by_department.items():
        try:
            await peer("planning", "POST", f"/internal/evaluate/{department_id}")
            with database("ledger") as db:
                many(db, "UPDATE pending_events SET sent=1,last_error='' WHERE id=%s",
                     [(event_id,) for event_id in event_ids])
        except Exception as error:
            with database("ledger") as db:
                many(db, "UPDATE pending_events SET last_error=%s WHERE id=%s",
                     [(str(error)[:300], event_id) for event_id in event_ids])
    return {"processed": len(events)}
