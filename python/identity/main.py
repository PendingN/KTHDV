import base64
import hashlib
import hmac
import re
import secrets
import struct
import time
from typing import Annotated
from urllib.parse import quote

import email_validator
from fastapi import Depends, HTTPException
from fastapi.security import OAuth2PasswordRequestForm
from jose import jwt
from pydantic import EmailStr, Field

from ..common import (
    ACCESS_TOKEN_EXPIRE_MINUTES,
    JWT_ALGORITHM,
    Admin,
    Internal,
    MessageOut,
    Model,
    Name,
    TokenOut,
    User,
    UserOut,
    database,
    ensure_jwt_keys,
    execute,
    load_private_key,
    load_public_key,
    password_hash,
    password_valid,
    require,
    Role,
    rows,
    service,
)

# Cho phép tên miền thử nghiệm .test (vd. browser-smoke.mjs) khi dùng EmailStr.
email_validator.TEST_ENVIRONMENT = True

SCHEMA = """
CREATE TABLE IF NOT EXISTS departments (
 id INTEGER PRIMARY KEY AUTO_INCREMENT, code VARCHAR(20) NOT NULL UNIQUE, name VARCHAR(120) NOT NULL,
 active INTEGER NOT NULL DEFAULT 1
);
CREATE TABLE IF NOT EXISTS users (
 id INTEGER PRIMARY KEY AUTO_INCREMENT, email VARCHAR(254) NOT NULL UNIQUE, name VARCHAR(120) NOT NULL,
 password VARCHAR(200) NOT NULL, role VARCHAR(12) NOT NULL DEFAULT 'employee', active INTEGER NOT NULL DEFAULT 1,
 department_id INTEGER NULL,
 failures INTEGER NOT NULL DEFAULT 0,
 locked_until DOUBLE NOT NULL DEFAULT 0,
 INDEX idx_users_role_dept (role, department_id),
 FOREIGN KEY(department_id) REFERENCES departments(id)
);
CREATE TABLE IF NOT EXISTS sessions (
 token_hash CHAR(64) PRIMARY KEY, user_id INTEGER NOT NULL, expires_at DOUBLE NOT NULL,
 INDEX idx_sessions_user_exp (user_id, expires_at),
 FOREIGN KEY(user_id) REFERENCES users(id)
);
CREATE TABLE IF NOT EXISTS user_bank_accounts (
 user_id INTEGER PRIMARY KEY, bank_bin CHAR(6) NOT NULL, account_no VARCHAR(19) NOT NULL,
 account_name VARCHAR(60) NOT NULL, updated_at DOUBLE NOT NULL,
 FOREIGN KEY(user_id) REFERENCES users(id)
);
CREATE TABLE IF NOT EXISTS user_totp (
 user_id INTEGER PRIMARY KEY, secret VARCHAR(64) NOT NULL, enabled INTEGER NOT NULL DEFAULT 0,
 last_step BIGINT NOT NULL DEFAULT 0, created_at DOUBLE NOT NULL,
 FOREIGN KEY(user_id) REFERENCES users(id)
);
"""
DEFAULT_DEPARTMENTS = (
    ("BGD", "Ban giám đốc"),
    ("KT", "Phòng Kế toán"),
    ("KD", "Phòng Kinh doanh"),
    ("KTH", "Phòng Kỹ thuật"),
    ("HCNS", "Phòng Hành chính - Nhân sự"),
)

app = service("identity", SCHEMA, {
    "Nhân viên": "SELECT u.id,u.email,u.name,u.role,u.active,u.department_id,d.name AS department "
                 "FROM users u LEFT JOIN departments d ON d.id=u.department_id ORDER BY u.id DESC LIMIT 200",
    "Phòng ban": "SELECT * FROM departments ORDER BY id",
}, [
    {"label": "Tạo tài khoản nhân viên", "method": "POST", "path": "/users", "body": {
        "email": "nhanvien@congty.vn", "name": "Nguyễn Văn A", "password": "", "department_id": 3}},
    {"label": "Phân quyền, chuyển phòng hoặc khóa tài khoản", "method": "PATCH", "path": "/users/{id}", "body": {
        "role": "manager", "department_id": 3, "active": True}},
    {"label": "Danh sách nhân viên", "method": "GET", "path": "/users", "body": None},
    {"label": "Tạo phòng ban", "method": "POST", "path": "/departments", "body": {"code": "MKT", "name": "Phòng Marketing"}},
    {"label": "Sửa hoặc ngừng phòng ban", "method": "PATCH", "path": "/departments/{id}", "body": {"name": "Phòng Marketing", "active": True}},
    {"label": "Danh sách phòng ban", "method": "GET", "path": "/departments", "body": None},
])


def _startup():
    ensure_jwt_keys()


app.state.on_startup = _startup


def seed_departments():
    with database("identity") as db:
        if execute(db, "SELECT COUNT(*) AS n FROM departments").fetchone()["n"] == 0:
            for code, name in DEFAULT_DEPARTMENTS:
                execute(db, "INSERT IGNORE INTO departments(code,name) VALUES(%s,%s)", (code, name))


class Register(Model):
    email: EmailStr
    name: Name
    password: Annotated[str, Field(min_length=8, max_length=128)]
    department_id: Annotated[int, Field(gt=0)] | None = None


class Login(Model):
    email: Annotated[str, Field(min_length=1, max_length=254)]
    password: Annotated[str, Field(min_length=1, max_length=128)]


class UserUpdate(Model):
    active: bool | None = None
    role: Role | None = None
    department_id: Annotated[int, Field(gt=0)] | None = None
    reset_totp: bool | None = None  # nhân viên mất điện thoại: admin tắt xác thực 2 lớp để bật lại


class BankAccount(Model):
    bank_bin: Annotated[str, Field(pattern=r"^\d{6}$")]
    account_no: Annotated[str, Field(pattern=r"^[0-9A-Za-z]{4,19}$")]
    account_name: Annotated[str, Field(min_length=2, max_length=60, pattern=r"^[A-Za-z0-9 .\-]+$")]


class BankAccountOut(Model):
    bank_bin: str | None = None
    account_no: str | None = None
    account_name: str | None = None


class PasswordOnly(Model):
    password: Annotated[str, Field(min_length=1, max_length=128)]


class TotpCode(Model):
    code: Annotated[str, Field(pattern=r"^\d{6}$")]


class TotpDisable(Model):
    password: Annotated[str, Field(min_length=1, max_length=128)]
    code: Annotated[str, Field(pattern=r"^\d{6}$")]


class TotpSetupOut(Model):
    secret: str
    uri: str


class SecurityOut(Model):
    totp_enabled: bool


class Department(Model):
    code: Annotated[str, Field(min_length=1, max_length=20, pattern=r"^[A-Za-z0-9_-]+$")]
    name: Name


class DepartmentUpdate(Model):
    name: Name
    active: bool = True


class DepartmentOut(Model):
    id: int
    code: str
    name: str
    active: int


class UserCreatedOut(Model):
    id: int
    email: str
    role: str
    department_id: int | None = None


class UserStatusOut(Model):
    id: int
    active: bool
    role: str
    department_id: int | None


class EmployeeOut(Model):
    id: int
    email: str
    name: str
    role: str
    active: int
    department_id: int | None
    department: str | None = None


class ContactOut(Model):
    id: int
    name: str
    email: str
    role: str
    department_id: int | None


class PublicKeyOut(Model):
    algorithm: str
    public_key: str


def _issue_login_token(email: str, password: str) -> dict:
    ensure_jwt_keys()
    normalized = email.strip().lower()
    now = time.time()
    with database("identity") as db:
        execute(db, "START TRANSACTION")
        account = execute(db, "SELECT * FROM users WHERE email=%s FOR UPDATE", (normalized,)).fetchone()
        if account and account["locked_until"] > now:
            raise HTTPException(429, "Thử lại sau 2 phút")
        if not account or not password_valid(password, account["password"]) or not account["active"]:
            if account:
                failures = account["failures"] + 1
                execute(db, "UPDATE users SET failures=%s,locked_until=%s WHERE id=%s", (
                    failures, now + 120 if failures >= 5 else 0, account["id"]))
                db.commit()
            raise HTTPException(401, "Thông tin đăng nhập không hợp lệ")
        jti = secrets.token_hex(16)
        iat = int(now)
        expires = iat + ACCESS_TOKEN_EXPIRE_MINUTES * 60
        claims = {
            "sub": str(account["id"]),
            "uid": account["id"],
            "email": account["email"],
            "name": account["name"],
            "role": account["role"],
            "dept": account["department_id"],
            "jti": jti,
            "iat": iat,
            "exp": expires,
        }
        token = jwt.encode(claims, load_private_key(), algorithm=JWT_ALGORITHM)
        execute(db, "DELETE FROM sessions WHERE expires_at<%s", (now,))
        execute(db, "INSERT INTO sessions(token_hash,user_id,expires_at) VALUES(%s,%s,%s)", (
            hashlib.sha256(jti.encode()).hexdigest(), account["id"], float(expires)))
        execute(db, "UPDATE users SET failures=0,locked_until=0 WHERE id=%s", (account["id"],))
        return {"access_token": token, "token_type": "bearer", "expires_at": float(expires)}


def _department_exists(db, department_id):
    if department_id is None:
        return
    found = execute(db, "SELECT id,active FROM departments WHERE id=%s", (department_id,)).fetchone()
    require(found is not None and found["active"], "Phòng ban không tồn tại hoặc đã ngừng hoạt động")


@app.post("/users", status_code=201, response_model=UserCreatedOut)
def register(payload: Register, current: Admin):
    """Chỉ admin cấp tài khoản; tài khoản mới luôn có vai trò nhân viên, admin phân quyền sau."""
    email = str(payload.email).lower()
    seed_departments()
    with database("identity") as db:
        _department_exists(db, payload.department_id)
        cursor = execute(db, "INSERT INTO users(email,name,password,department_id) VALUES(%s,%s,%s,%s)", (
            email, payload.name, password_hash(payload.password), payload.department_id))
        return {"id": cursor.lastrowid, "email": email, "role": "employee", "department_id": payload.department_id}


@app.get("/departments", response_model=list[DepartmentOut])
def departments():
    """Danh sách phòng ban công khai để chọn khi đăng ký."""
    seed_departments()
    with database("identity") as db:
        return rows(db, "SELECT * FROM departments ORDER BY id")


@app.post("/departments", status_code=201, response_model=DepartmentOut)
def create_department(payload: Department, current: Admin):
    with database("identity") as db:
        cursor = execute(db, "INSERT INTO departments(code,name) VALUES(%s,%s)", (payload.code.upper(), payload.name))
        return {"id": cursor.lastrowid, "code": payload.code.upper(), "name": payload.name, "active": 1}


@app.patch("/departments/{department_id}", response_model=DepartmentOut)
def update_department(department_id: int, payload: DepartmentUpdate, current: Admin):
    with database("identity") as db:
        found = execute(db, "SELECT * FROM departments WHERE id=%s", (department_id,)).fetchone()
        require(found is not None, "Không tìm thấy phòng ban", 404)
        execute(db, "UPDATE departments SET name=%s,active=%s WHERE id=%s", (payload.name, int(payload.active), department_id))
        return {**found, "name": payload.name, "active": int(payload.active)}


@app.get("/users", response_model=list[EmployeeOut])
def list_users(current: User):
    """Admin, giám đốc, kế toán xem toàn công ty; trưởng phòng xem phòng mình."""
    require(current["role"] in ("admin", "director", "accountant", "manager"), "Không có quyền xem danh sách nhân viên", 403)
    sql = ("SELECT u.id,u.email,u.name,u.role,u.active,u.department_id,d.name AS department "
           "FROM users u LEFT JOIN departments d ON d.id=u.department_id")
    with database("identity") as db:
        if current["role"] == "manager":
            return rows(db, sql + " WHERE u.department_id=%s ORDER BY u.name", (current["department_id"],))
        return rows(db, sql + " ORDER BY u.name")


@app.get("/internal/users", response_model=list[ContactOut])
def internal_users(access: Internal, role: str | None = None, department_id: int | None = None):
    """Các service khác dùng để tìm người cần nhận thông báo (trưởng phòng, kế toán, giám đốc)."""
    sql, args = "SELECT id,name,email,role,department_id FROM users WHERE active=1", []
    if role:
        sql += " AND role=%s"
        args.append(role)
    if department_id is not None:
        sql += " AND department_id=%s"
        args.append(department_id)
    with database("identity") as db:
        return rows(db, sql + " ORDER BY id", tuple(args))


@app.post("/auth/login", response_model=TokenOut)
def login(payload: Login):
    return _issue_login_token(payload.email, payload.password)


@app.post("/token", response_model=TokenOut)
def token_login(form_data: Annotated[OAuth2PasswordRequestForm, Depends()]):
    return _issue_login_token(form_data.username, form_data.password)


@app.get("/auth/public-key", response_model=PublicKeyOut)
def public_key():
    return {"algorithm": JWT_ALGORITHM, "public_key": load_public_key()}


@app.get("/auth/me", response_model=UserOut)
def me(current: User):
    return {key: value for key, value in current.items() if key in ("id", "email", "name", "role", "active", "department_id")}


@app.post("/auth/logout", response_model=MessageOut)
def logout(current: User):
    with database("identity") as db:
        execute(db, "DELETE FROM sessions WHERE token_hash=%s", (
            hashlib.sha256(current["jti"].encode()).hexdigest(),))
    return {"message": "Đã đăng xuất"}


# ---- Xác thực 2 lớp (TOTP, RFC 6238): mã 6 số đổi mỗi 30 giây trong ứng dụng như Google Authenticator ----
TOTP_STEP = 30


def totp_code(secret: str, step: int) -> str:
    key = base64.b32decode(secret + "=" * (-len(secret) % 8), casefold=True)
    digest = hmac.new(key, struct.pack(">Q", step), hashlib.sha1).digest()
    offset = digest[-1] & 0x0F
    number = struct.unpack(">I", digest[offset:offset + 4])[0] & 0x7FFFFFFF
    return f"{number % 1_000_000:06d}"


def totp_match(secret: str, code: str, last_step: int, now: float | None = None) -> int | None:
    """Trả về bước thời gian khớp (lệch tối đa ±1 bước cho đồng hồ điện thoại), hoặc None.

    Mã đã dùng (bước <= last_step) bị từ chối để không ai dùng lại mã vừa nhìn thấy.
    """
    current = int((time.time() if now is None else now) // TOTP_STEP)
    for step in (current - 1, current, current + 1):
        if step > last_step and hmac.compare_digest(totp_code(secret, step), code):
            return step
    return None


def check_totp(db, user_id: int, code: str | None) -> None:
    row = execute(db, "SELECT * FROM user_totp WHERE user_id=%s AND enabled=1 FOR UPDATE", (user_id,)).fetchone()
    require(row is not None, "Khoản này cần xác thực 2 lớp. Vào Cài đặt để bật trước khi thực hiện.", 403)
    require(code is not None and re.fullmatch(r"\d{6}", code), "Nhập mã xác thực 6 số trong ứng dụng", 422)
    step = totp_match(row["secret"], code, int(row["last_step"]))
    require(step is not None, "Mã xác thực 2 lớp không đúng hoặc đã dùng", 422)
    execute(db, "UPDATE user_totp SET last_step=%s WHERE user_id=%s", (step, user_id))


def _password_ok(db, user_id: int, password: str) -> dict:
    """Kiểm tra mật khẩu, tính lượt sai như khi đăng nhập (sai 5 lần khóa 2 phút)."""
    now = time.time()
    account = execute(db, "SELECT * FROM users WHERE id=%s FOR UPDATE", (user_id,)).fetchone()
    require(account is not None and account["active"], "Tài khoản không hoạt động", 403)
    if account["locked_until"] > now:
        raise HTTPException(429, "Nhập sai mật khẩu nhiều lần, thử lại sau 2 phút")
    if not password_valid(password, account["password"]):
        failures = account["failures"] + 1
        execute(db, "UPDATE users SET failures=%s,locked_until=%s WHERE id=%s", (
            failures, now + 120 if failures >= 5 else 0, account["id"]))
        db.commit()
        raise HTTPException(401, "Mật khẩu xác thực không đúng")
    execute(db, "UPDATE users SET failures=0 WHERE id=%s", (account["id"],))
    return account


@app.get("/me/security", response_model=SecurityOut)
def my_security(current: User):
    with database("identity") as db:
        row = execute(db, "SELECT enabled FROM user_totp WHERE user_id=%s", (current["id"],)).fetchone()
    return {"totp_enabled": bool(row and row["enabled"])}


@app.post("/me/totp/setup", response_model=TotpSetupOut)
def totp_setup(payload: PasswordOnly, current: User):
    """Tạo khóa bí mật mới (chưa bật). Người dùng quét mã QR rồi nhập mã 6 số để bật."""
    secret = base64.b32encode(secrets.token_bytes(20)).decode().rstrip("=")
    with database("identity") as db:
        execute(db, "START TRANSACTION")
        try:
            _password_ok(db, current["id"], payload.password)
        except HTTPException as error:
            if error.status_code == 401:
                raise HTTPException(422, error.detail) from error
            raise
        existing = execute(db, "SELECT enabled FROM user_totp WHERE user_id=%s FOR UPDATE", (current["id"],)).fetchone()
        require(not (existing and existing["enabled"]), "Xác thực 2 lớp đang bật. Tắt trước nếu muốn đổi điện thoại.", 409)
        execute(db, "REPLACE INTO user_totp(user_id,secret,enabled,last_step,created_at) VALUES(%s,%s,0,0,%s)",
                (current["id"], secret, time.time()))
    label = quote(f"Finova:{current['email']}")
    return {"secret": secret, "uri": f"otpauth://totp/{label}?secret={secret}&issuer=Finova&digits=6&period={TOTP_STEP}"}


@app.post("/me/totp/enable", response_model=SecurityOut)
def totp_enable(payload: TotpCode, current: User):
    with database("identity") as db:
        execute(db, "START TRANSACTION")
        row = execute(db, "SELECT * FROM user_totp WHERE user_id=%s FOR UPDATE", (current["id"],)).fetchone()
        require(row is not None and not row["enabled"], "Chưa tạo mã QR hoặc xác thực 2 lớp đã bật", 409)
        step = totp_match(row["secret"], payload.code, int(row["last_step"]))
        require(step is not None, "Mã chưa đúng. Kiểm tra giờ trên điện thoại rồi nhập mã mới.", 422)
        execute(db, "UPDATE user_totp SET enabled=1,last_step=%s WHERE user_id=%s", (step, current["id"]))
    return {"totp_enabled": True}


@app.post("/me/totp/disable", response_model=SecurityOut)
def totp_disable(payload: TotpDisable, current: User):
    with database("identity") as db:
        execute(db, "START TRANSACTION")
        try:
            _password_ok(db, current["id"], payload.password)
        except HTTPException as error:
            if error.status_code == 401:
                raise HTTPException(422, error.detail) from error
            raise
        check_totp(db, current["id"], payload.code)
        execute(db, "DELETE FROM user_totp WHERE user_id=%s", (current["id"],))
    return {"totp_enabled": False}


@app.get("/me/bank-account", response_model=BankAccountOut)
def my_bank_account(current: User):
    """Tài khoản nhận tiền của chính mình: điền sẵn khi xin kinh phí để kế toán chuyển khoản bằng VietQR."""
    with database("identity") as db:
        row = execute(db, "SELECT bank_bin,account_no,account_name FROM user_bank_accounts WHERE user_id=%s",
                      (current["id"],)).fetchone()
    return row or {}


@app.put("/me/bank-account", response_model=BankAccountOut)
def save_bank_account(payload: BankAccount, current: User):
    values = (payload.bank_bin, payload.account_no, payload.account_name.upper())
    with database("identity") as db:
        execute(db, "REPLACE INTO user_bank_accounts(user_id,bank_bin,account_no,account_name,updated_at) "
                    "VALUES(%s,%s,%s,%s,%s)", (current["id"], *values, time.time()))
    return dict(zip(("bank_bin", "account_no", "account_name"), values))


class SessionCheck(Model):
    jti: Annotated[str, Field(min_length=1, max_length=64)]


@app.post("/internal/sessions/check", response_model=ContactOut)
def check_session(payload: SessionCheck, access: Internal):
    """Các service khác hỏi phiên còn hiệu lực không và lấy vai trò, phòng ban hiện tại của tài khoản.

    Nhờ vậy đăng xuất, khóa tài khoản hay đổi vai trò có hiệu lực ngay ở mọi service, không chờ JWT hết hạn.
    """
    with database("identity") as db:
        found = execute(
            db,
            "SELECT u.id,u.name,u.email,u.role,u.department_id FROM sessions s JOIN users u ON u.id=s.user_id "
            "WHERE s.token_hash=%s AND s.expires_at>%s AND u.active=1",
            (hashlib.sha256(payload.jti.encode()).hexdigest(), time.time()),
        ).fetchone()
    require(found is not None, "Phiên đã hết hạn hoặc tài khoản bị khóa", 401)
    return found


class VerifyPassword(Model):
    user_id: Annotated[int, Field(gt=0)]
    password: Annotated[str, Field(min_length=1, max_length=128)]
    otp: Annotated[str, Field(max_length=6)] | None = None
    require_otp: bool = False


@app.post("/internal/verify-password", response_model=MessageOut)
def verify_password(payload: VerifyPassword, access: Internal):
    """Xác thực lại mật khẩu khi ký duyệt/gửi đề nghị. Sai 5 lần khóa 2 phút như khi đăng nhập.

    Khoản chi lớn (require_otp) cần thêm mã xác thực 2 lớp; mật khẩu sai thì không xét mã.
    """
    with database("identity") as db:
        execute(db, "START TRANSACTION")
        _password_ok(db, payload.user_id, payload.password)
        if payload.require_otp:
            db.commit()  # giữ việc xóa lượt sai mật khẩu kể cả khi mã 2 lớp sai
            execute(db, "START TRANSACTION")
            check_totp(db, payload.user_id, payload.otp)
    return {"message": "Đã xác thực"}


@app.patch("/users/{user_id}", response_model=UserStatusOut)
def update_user(user_id: int, payload: UserUpdate, current: Admin):
    """Admin khóa/mở, đổi vai trò hoặc chuyển phòng ban. Thay đổi buộc người đó đăng nhập lại."""
    with database("identity") as db:
        account = execute(db, "SELECT id,role,active,department_id FROM users WHERE id=%s", (user_id,)).fetchone()
        require(account is not None, "Không tìm thấy tài khoản", 404)
        require(account["role"] != "admin" or user_id == current["id"] and payload.active is not False,
                "Không sửa tài khoản admin khác", 403)
        require(not (user_id == current["id"] and payload.role not in (None, "admin")), "Không tự hạ quyền admin", 403)
        fields = payload.model_dump(exclude_unset=True)
        role = fields.get("role", account["role"])
        department_id = fields.get("department_id", account["department_id"])
        active = fields.get("active", bool(account["active"]))
        _department_exists(db, department_id if "department_id" in fields else None)
        require(role not in ("employee", "manager") or department_id is not None,
                "Nhân viên và trưởng phòng phải thuộc một phòng ban")
        execute(db, "UPDATE users SET role=%s,department_id=%s,active=%s WHERE id=%s", (
            role, department_id, int(active), user_id))
        if fields.pop("reset_totp", False):
            execute(db, "DELETE FROM user_totp WHERE user_id=%s", (user_id,))
        if fields:
            execute(db, "DELETE FROM sessions WHERE user_id=%s", (user_id,))
    return {"id": user_id, "active": active, "role": role, "department_id": department_id}
