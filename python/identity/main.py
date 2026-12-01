import hashlib
import secrets
import time
from typing import Annotated

import email_validator
from fastapi import Depends, HTTPException
from fastapi.security import OAuth2PasswordRequestForm
from jose import jwt
from pydantic import EmailStr, Field

from ..common import (
    ACCESS_TOKEN_EXPIRE_MINUTES,
    JWT_ALGORITHM,
    Admin,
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
    service,
)

# Cho phép tên miền thử nghiệm .test (vd. browser-smoke.mjs) khi dùng EmailStr.
email_validator.TEST_ENVIRONMENT = True

SCHEMA = """
CREATE TABLE IF NOT EXISTS users (
 id INTEGER PRIMARY KEY AUTO_INCREMENT, email VARCHAR(254) NOT NULL UNIQUE, name VARCHAR(120) NOT NULL,
 password VARCHAR(200) NOT NULL, role VARCHAR(10) NOT NULL DEFAULT 'user', active INTEGER NOT NULL DEFAULT 1,
 failures INTEGER NOT NULL DEFAULT 0,
 locked_until DOUBLE NOT NULL DEFAULT 0
);
CREATE TABLE IF NOT EXISTS sessions (
 token_hash CHAR(64) PRIMARY KEY, user_id INTEGER NOT NULL, expires_at DOUBLE NOT NULL,
 INDEX idx_sessions_user_exp (user_id, expires_at),
 FOREIGN KEY(user_id) REFERENCES users(id)
);
"""
app = service("identity", SCHEMA, {
    "Người dùng": "SELECT id,email,name,role,active FROM users ORDER BY id DESC LIMIT 200"
}, [
    {"label": "Tạo người dùng", "method": "POST", "path": "/users", "body": {
        "email": "ban@example.com", "name": "Thành viên", "password": ""}},
    {"label": "Khóa hoặc mở tài khoản", "method": "PATCH", "path": "/users/{id}", "body": {"active": False}},
])
app.state.on_startup = ensure_jwt_keys


class Register(Model):
    email: EmailStr
    name: Name
    password: Annotated[str, Field(min_length=8, max_length=128)]


class Login(Model):
    email: Annotated[str, Field(min_length=1, max_length=254)]
    password: Annotated[str, Field(min_length=1, max_length=128)]


class UserStatus(Model):
    active: bool


class UserCreatedOut(Model):
    id: int
    email: str
    role: str


class UserStatusOut(Model):
    id: int
    active: bool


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


@app.post("/users", status_code=201, response_model=UserCreatedOut)
def register(payload: Register):
    email = str(payload.email).lower()
    with database("identity") as db:
        cursor = execute(db, "INSERT INTO users(email,name,password) VALUES(%s,%s,%s)", (
            email, payload.name, password_hash(payload.password)))
        return {"id": cursor.lastrowid, "email": email, "role": "user"}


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
    return {key: value for key, value in current.items() if key in ("id", "email", "name", "role", "active")}


@app.post("/auth/logout", response_model=MessageOut)
def logout(current: User):
    with database("identity") as db:
        execute(db, "DELETE FROM sessions WHERE token_hash=%s", (
            hashlib.sha256(current["jti"].encode()).hexdigest(),))
    return {"message": "Đã đăng xuất"}


@app.patch("/users/{user_id}", response_model=UserStatusOut)
def set_status(user_id: int, payload: UserStatus, current: Admin):
    with database("identity") as db:
        account = execute(db, "SELECT id,role FROM users WHERE id=%s", (user_id,)).fetchone()
        require(account is not None, "Không tìm thấy tài khoản", 404)
        require(account["role"] != "admin", "Không khóa tài khoản admin", 403)
        execute(db, "UPDATE users SET active=%s WHERE id=%s", (int(payload.active), user_id))
        if not payload.active:
            execute(db, "DELETE FROM sessions WHERE user_id=%s", (user_id,))
    return {"id": user_id, "active": payload.active}
