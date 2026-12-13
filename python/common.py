"""Kết nối MySQL và xác thực RS256 JWT cho hai service Python."""

import hashlib
import hmac
import json
import logging
import os
import re
import secrets
import time
from contextlib import asynccontextmanager, contextmanager
from contextvars import ContextVar
from decimal import Decimal
from pathlib import Path
from typing import Annotated, Any, Literal

import httpx
import pymysql
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import rsa
from fastapi import Depends, FastAPI, Header, HTTPException, Request
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import HTMLResponse, JSONResponse
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer
from jose import JWTError, jwt
from pwdlib import PasswordHash
from pwdlib.exceptions import PwdlibError
from pydantic import BaseModel, ConfigDict, Field

NAMES = ("identity", "ledger", "planning", "recurring", "fx", "reporting")
ROOT = Path(__file__).resolve().parent.parent
PORT_BASE = int(os.getenv("PORT_BASE", "8001"))
SCALES = {"VND": 0, "USD": 2, "EUR": 2, "JPY": 0}
Currency = Literal["VND", "USD", "EUR", "JPY"]
Name = Annotated[str, Field(min_length=1, max_length=120, pattern=r".*\S.*")]
PositiveMoney = Annotated[Decimal, Field(gt=0, le=Decimal("1000000000000"))]
JWT_ALGORITHM = "RS256"
ACCESS_TOKEN_EXPIRE_MINUTES = int(os.getenv("ACCESS_TOKEN_EXPIRE_MINUTES", "480"))
CORS_ORIGIN_REGEX = os.getenv("CORS_ORIGIN_REGEX", r"^http://(127\.0\.0\.1|localhost)(:\d+)?$")
# Vai trò trong công ty: nhân viên, trưởng phòng, kế toán, giám đốc và quản trị hệ thống.
ROLES = ("employee", "manager", "accountant", "director", "admin")
Role = Literal["employee", "manager", "accountant", "chief", "director", "admin"]  # chief: kế toán trưởng
FINANCE_ROLES = ("accountant", "chief", "director", "admin")  # chief: kế toán trưởng

_pwd_hasher = PasswordHash.recommended()
_request_id_var: ContextVar[str | None] = ContextVar("request_id", default=None)


class Model(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)


class HealthOut(Model):
    service: str
    status: str
    database: str | None = None


class LoginProxyIn(Model):
    email: Annotated[str, Field(min_length=1, max_length=254)]
    password: Annotated[str, Field(min_length=1, max_length=128)]


class TokenOut(Model):
    access_token: str
    token_type: str = "bearer"
    expires_at: float


class UserOut(Model):
    id: int
    email: str
    name: str
    role: str
    active: int
    department_id: int | None = None


class MessageOut(Model):
    message: str


class ServiceLinkOut(Model):
    name: str
    url: str


class AdminActionOut(Model):
    label: str
    method: str
    path: str
    body: dict[str, Any] | None = None


class AdminActionsOut(Model):
    service: str
    actions: list[AdminActionOut]
    services: list[ServiceLinkOut]


def _private_key_path() -> Path:
    return Path(os.getenv("JWT_PRIVATE_KEY_FILE", str(ROOT / "data" / "jwt_private.pem")))


def _public_key_path() -> Path:
    return Path(os.getenv("JWT_PUBLIC_KEY_FILE", str(ROOT / "data" / "jwt_public.pem")))


def _normalize_pem(value: str) -> str:
    return value.replace("\\n", "\n").strip() + "\n"


def _derive_public_pem(private_pem: str) -> str:
    private_key = serialization.load_pem_private_key(private_pem.encode("utf-8"), password=None)
    return private_key.public_key().public_bytes(
        encoding=serialization.Encoding.PEM,
        format=serialization.PublicFormat.SubjectPublicKeyInfo,
    ).decode("utf-8")


def _write_exclusive(path: Path, content: str) -> bool:
    try:
        with path.open("x", encoding="utf-8") as stream:
            stream.write(content)
        return True
    except FileExistsError:
        return False


def ensure_jwt_keys() -> tuple[Path, Path]:
    priv_path = _private_key_path()
    pub_path = _public_key_path()
    env_private = os.getenv("JWT_PRIVATE_KEY")
    env_public = os.getenv("JWT_PUBLIC_KEY")

    if env_private:
        priv_pem = _normalize_pem(env_private)
        if not env_public and not pub_path.is_file():
            pub_path.parent.mkdir(parents=True, exist_ok=True)
            _write_exclusive(pub_path, _derive_public_pem(priv_pem))
        return priv_path, pub_path

    if priv_path.is_file():
        if not env_public and not pub_path.is_file():
            pub_path.parent.mkdir(parents=True, exist_ok=True)
            _write_exclusive(pub_path, _derive_public_pem(priv_path.read_text(encoding="utf-8")))
        return priv_path, pub_path

    private_key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    priv_pem = private_key.private_bytes(
        encoding=serialization.Encoding.PEM,
        format=serialization.PrivateFormat.PKCS8,
        encryption_algorithm=serialization.NoEncryption(),
    ).decode("utf-8")

    priv_path.parent.mkdir(parents=True, exist_ok=True)
    created = _write_exclusive(priv_path, priv_pem)
    if created and os.name != "nt":
        os.chmod(priv_path, 0o600)

    if not env_public:
        pub_path.parent.mkdir(parents=True, exist_ok=True)
        if created:
            pub_path.write_text(_derive_public_pem(priv_pem), encoding="utf-8")
        elif not pub_path.is_file():
            _write_exclusive(pub_path, _derive_public_pem(priv_path.read_text(encoding="utf-8")))
    return priv_path, pub_path


def load_private_key() -> str:
    env_private = os.getenv("JWT_PRIVATE_KEY")
    if env_private:
        return _normalize_pem(env_private)
    path = _private_key_path()
    if not path.is_file():
        raise FileNotFoundError(f"Không tìm thấy khóa bí mật JWT tại {path}")
    return path.read_text(encoding="utf-8")


def load_public_key() -> str:
    env_public = os.getenv("JWT_PUBLIC_KEY")
    if env_public:
        return _normalize_pem(env_public)
    path = _public_key_path()
    if path.is_file():
        return path.read_text(encoding="utf-8")
    env_private = os.getenv("JWT_PRIVATE_KEY")
    if env_private:
        return _derive_public_pem(_normalize_pem(env_private))
    priv_path = _private_key_path()
    if priv_path.is_file():
        return _derive_public_pem(priv_path.read_text(encoding="utf-8"))
    raise FileNotFoundError(f"Không tìm thấy khóa công khai JWT tại {path}")


def money(value: Decimal, currency: str) -> int:
    scaled = value * 10 ** SCALES[currency]
    if not value.is_finite() or scaled != scaled.to_integral_value():
        raise HTTPException(422, f"Số tiền {currency} có quá nhiều chữ số thập phân")
    return int(scaled)


def settings():
    path = ROOT / "config.local.json"
    config = json.loads(path.read_text(encoding="utf-8-sig")) if path.exists() else {}
    return {
        "host": os.getenv("DB_HOST", config.get("host", "127.0.0.1")),
        "port": int(os.getenv("DB_PORT", config.get("port", 3306))),
        "user": os.getenv("DB_USER", config.get("user", "root")),
        "password": os.getenv("DB_PASSWORD", config.get("password", "")),
        "prefix": os.getenv("DB_PREFIX", config.get("prefix", "kthdv_cty_")),
    }


def database_name(name):
    value = settings()["prefix"] + name
    require(name in NAMES and re.fullmatch(r"[a-zA-Z0-9_]{1,64}", value), "Tên database không hợp lệ")
    return value


@contextmanager
def database(name: str | None = None):
    config = settings()
    config.pop("prefix")
    connection = pymysql.connect(**config, database=database_name(name) if name else None,
                                 charset="utf8mb4", cursorclass=pymysql.cursors.DictCursor,
                                 connect_timeout=5, read_timeout=10, write_timeout=10)
    try:
        yield connection
        connection.commit()
    except BaseException:
        connection.rollback()
        raise
    finally:
        connection.close()


def execute(connection, sql, args=()):
    cursor = connection.cursor()
    cursor.execute(sql, args)
    return cursor


def many(connection, sql, args):
    cursor = connection.cursor()
    cursor.executemany(sql, args)
    return cursor


def rows(connection, sql, args=()):
    return execute(connection, sql, args).fetchall()


def initialize(name, schema):
    with database() as connection:
        execute(connection, f"CREATE DATABASE IF NOT EXISTS `{database_name(name)}` CHARACTER SET utf8mb4 COLLATE utf8mb4_unicode_ci")
    with database(name) as connection:
        for statement in schema.split(";"):
            if statement.strip():
                execute(connection, statement + " ENGINE=InnoDB")


def owned(connection, table: str, record_id: int, user_id: int):
    # Table names are constants supplied by our route handlers, never request data.
    row = execute(connection,
        f"SELECT * FROM {table} WHERE id=%s AND user_id=%s FOR UPDATE", (record_id, user_id)
    ).fetchone()
    if row is None:
        raise HTTPException(404, "Không tìm thấy dữ liệu thuộc người dùng")
    return dict(row)


def require(condition, message, status=422):
    if not condition:
        raise HTTPException(status, message)


def password_hash(password: str, salt: str | None = None) -> str:
    if salt is not None:
        digest = hashlib.scrypt(password.encode(), salt=bytes.fromhex(salt), n=16384, r=8, p=1)
        return f"{salt}:{digest.hex()}"
    return _pwd_hasher.hash(password)


def password_valid(password: str, stored: str) -> bool:
    if not stored:
        return False
    if stored.startswith("$argon2"):
        try:
            return _pwd_hasher.verify(password, stored)
        except PwdlibError:
            return False
    if ":" in stored:
        salt = stored.split(":", 1)[0]
        try:
            return hmac.compare_digest(password_hash(password, salt), stored)
        except ValueError:
            return False
    return False


def internal_key(x_service_key: str | None = Header(default=None)):
    expected = os.getenv("INTERNAL_KEY", "")
    if not expected or not x_service_key or not hmac.compare_digest(expected, x_service_key):
        raise HTTPException(403, "Chỉ dành cho giao tiếp nội bộ")


Internal = Annotated[None, Depends(internal_key)]


async def peer(name: str, method: str, path: str, *, token=None, user_id=None, **kwargs):
    headers = dict(kwargs.pop("headers", {}) or {})
    if token:
        headers["Authorization"] = f"Bearer {token}"
    else:
        headers["X-Service-Key"] = os.getenv("INTERNAL_KEY", "")
        if user_id is not None:
            headers["X-User-ID"] = str(user_id)
    request_id = _request_id_var.get()
    if request_id and "X-Request-ID" not in headers:
        headers["X-Request-ID"] = request_id
    url = os.getenv(f"{name.upper()}_URL", f"http://127.0.0.1:{PORT_BASE + NAMES.index(name)}").rstrip("/")
    try:
        async with httpx.AsyncClient(timeout=10, trust_env=False) as client:
            response = await client.request(method, url + path, headers=headers, **kwargs)
    except httpx.HTTPError as exc:
        raise HTTPException(503, f"Service {name} không kết nối được") from exc
    if response.is_error:
        try:
            payload = response.json()
            detail = payload.get("detail", f"Service {name} báo lỗi") if isinstance(payload, dict) else f"Service {name} báo lỗi"
        except ValueError:
            detail = f"Service {name} báo lỗi"
        status_code = 502 if response.status_code >= 500 else response.status_code
        raise HTTPException(status_code, detail)
    try:
        return response.json()
    except ValueError as exc:
        raise HTTPException(502, f"Service {name} trả dữ liệu không hợp lệ") from exc


bearer = HTTPBearer(auto_error=False)


def user(
    request: Request,
    credentials: Annotated[HTTPAuthorizationCredentials | None, Depends(bearer)],
):
    if not credentials or not credentials.credentials:
        raise HTTPException(401, "Cần đăng nhập", headers={"WWW-Authenticate": "Bearer"})
    token = credentials.credentials
    try:
        public_key = load_public_key()
        claims = jwt.decode(
            token,
            public_key,
            algorithms=[JWT_ALGORITHM],
            options={"require_exp": True},
        )
        raw_sub = claims["sub"]
        if isinstance(raw_sub, bool):
            raise ValueError("Invalid subject claim")
        user_id = int(raw_sub)
        email = claims["email"]
        role = claims["role"]
        department_id = claims.get("dept")
        if department_id is not None and (isinstance(department_id, bool) or not isinstance(department_id, int)):
            raise ValueError("Invalid department claim")
        if not isinstance(email, str) or not email or not isinstance(role, str) or not role:
            raise ValueError("Missing identity claims")
    except (JWTError, ValueError, TypeError, KeyError) as exc:
        raise HTTPException(
            401,
            "Phiên đã hết hạn hoặc token không hợp lệ",
            headers={"WWW-Authenticate": "Bearer"},
        ) from exc

    if request.app.state.name == "identity":
        jti = claims.get("jti")
        if not isinstance(jti, str) or not jti:
            raise HTTPException(
                401,
                "Phiên đã hết hạn hoặc token không hợp lệ",
                headers={"WWW-Authenticate": "Bearer"},
            )
        with database("identity") as connection:
            found = execute(
                connection,
                "SELECT u.id,u.email,u.name,u.role,u.active,u.department_id "
                "FROM sessions s JOIN users u ON u.id=s.user_id "
                "WHERE s.token_hash=%s AND s.expires_at>%s AND u.active=1",
                (hashlib.sha256(jti.encode()).hexdigest(), time.time()),
            ).fetchone()
        if found is None:
            raise HTTPException(
                401,
                "Phiên đã hết hạn hoặc tài khoản bị khóa",
                headers={"WWW-Authenticate": "Bearer"},
            )
        result = dict(found)
        result["token"] = token
        result["jti"] = jti
        return result

    # JWT chỉ chứng minh token do Identity ký; phiên còn hiệu lực và vai trò hiện tại phải hỏi Identity,
    # để đăng xuất, khóa tài khoản hoặc đổi vai trò có hiệu lực ngay thay vì chờ token hết hạn.
    jti = claims.get("jti")
    if not isinstance(jti, str) or not jti:
        raise HTTPException(401, "Phiên đã hết hạn hoặc token không hợp lệ", headers={"WWW-Authenticate": "Bearer"})
    fresh = session_user(jti)
    require(fresh["id"] == user_id, "Phiên đã hết hạn hoặc token không hợp lệ", 401)
    return {
        "id": user_id,
        "email": fresh["email"],
        "name": str(fresh.get("name") or ""),
        "role": fresh["role"],
        "active": 1,
        "department_id": fresh.get("department_id"),
        "token": token,
        "jti": jti,
    }


SESSION_CACHE_SECONDS = 10
_session_cache: dict[str, tuple[float, dict]] = {}


def session_user(jti: str) -> dict:
    """Hỏi Identity phiên còn hiệu lực không; nhớ kết quả vài giây để không gọi Identity ở mọi request."""
    now = time.monotonic()
    cached = _session_cache.get(jti)
    if cached and cached[0] > now:
        return cached[1]
    url = os.getenv("IDENTITY_URL", f"http://127.0.0.1:{PORT_BASE}").rstrip("/")
    try:
        with httpx.Client(timeout=5, trust_env=False) as client:
            response = client.post(url + "/internal/sessions/check", json={"jti": jti},
                                   headers={"X-Service-Key": os.getenv("INTERNAL_KEY", "")})
    except httpx.HTTPError as exc:
        raise HTTPException(503, "Service identity không kết nối được") from exc
    if response.status_code == 401:
        _session_cache.pop(jti, None)
        raise HTTPException(401, "Phiên đã hết hạn hoặc tài khoản bị khóa", headers={"WWW-Authenticate": "Bearer"})
    if response.is_error:
        raise HTTPException(503, "Chưa kiểm tra được phiên đăng nhập")
    found = response.json()
    if len(_session_cache) > 5000:
        _session_cache.clear()
    _session_cache[jti] = (now + SESSION_CACHE_SECONDS, found)
    return found


User = Annotated[dict, Depends(user)]


def admin(current: User):
    require(current["role"] == "admin", "Cần quyền admin", 403)
    return current


Admin = Annotated[dict, Depends(admin)]


def roles(*allowed: str):
    """Tạo dependency chỉ cho phép một số vai trò gọi API."""
    def check(current: User):
        require(current["role"] in allowed, "Vai trò của bạn không được phép thực hiện thao tác này", 403)
        return current
    return Depends(check)


Finance = Annotated[dict, roles(*FINANCE_ROLES)]
Accountant = Annotated[dict, roles("accountant", "admin")]


def service(name: str, schema: str, tables: dict[str, str], actions: list[dict]):
    @asynccontextmanager
    async def lifespan(app):
        if app.state.schema:
            on_startup = getattr(app.state, "on_startup", None)
            if on_startup is not None:
                on_startup()
            initialize(name, app.state.schema)
        yield

    app = FastAPI(title=f"{name.title()} Service", version="0.1.0", lifespan=lifespan)
    app.state.name = name
    app.state.schema = schema
    # Cổng giao diện (3000) và trang quản trị chạy ở cổng khác với API nên cần CORS cho localhost.
    app.add_middleware(
        CORSMiddleware,
        allow_origin_regex=os.getenv("CORS_ORIGIN_REGEX", CORS_ORIGIN_REGEX),
        allow_methods=["GET", "POST", "PUT", "PATCH", "DELETE"],
        allow_headers=["Authorization", "Content-Type", "Idempotency-Key", "X-Request-ID"],
        expose_headers=["X-Request-ID"],
    )

    @app.middleware("http")
    async def request_id_middleware(request: Request, call_next):
        incoming = (request.headers.get("X-Request-ID") or "").strip()[:64]
        request_id = incoming or secrets.token_hex(8)
        request.state.request_id = request_id
        ctx_token = _request_id_var.set(request_id)
        try:
            response = await call_next(request)
        finally:
            _request_id_var.reset(ctx_token)
        response.headers["X-Request-ID"] = request_id
        return response

    @app.exception_handler(pymysql.IntegrityError)
    async def integrity_error(request, exc):
        return JSONResponse(status_code=409, content={"detail": "Dữ liệu trùng hoặc vi phạm ràng buộc"})

    @app.exception_handler(pymysql.OperationalError)
    async def database_error(request, exc):
        logging.exception("Lỗi MySQL", exc_info=exc)
        unavailable = exc.args[0] in (1040, 2002, 2003, 2006, 2013)
        return JSONResponse(
            status_code=503 if unavailable else 500,
            content={"detail": "Chưa kết nối được cơ sở dữ liệu. Kiểm tra MySQL rồi thử lại."
                     if unavailable else "Lỗi xử lý dữ liệu"},
        )

    @app.get("/health", response_model=HealthOut)
    def health():
        if app.state.schema:
            with database(name) as conn:
                execute(conn, "SELECT 1")
            return {"service": name, "status": "ok", "database": "connected"}
        return {"service": name, "status": "ok"}

    @app.get("/", response_class=HTMLResponse)
    @app.get("/admin", response_class=HTMLResponse)
    def page():
        return (ROOT / "giao_dien" / "admin.html").read_text(encoding="utf-8")

    def console_user(current: User):
        # Trang quản trị chỉ dành cho admin hệ thống; kế toán làm việc ở cổng giao diện (3000).
        require(current["role"] == "admin", "Cần quyền admin", 403)
        return current

    Console = Annotated[dict, Depends(console_user)]

    @app.get("/admin/actions", response_model=AdminActionsOut)
    def admin_actions(current: Console):
        return {"service": name, "actions": actions, "services": [
            {"name": item, "url": f"http://127.0.0.1:{PORT_BASE + index}/admin"}
            for index, item in enumerate(NAMES)
        ]}

    @app.get("/admin/data", response_model=dict[str, list[dict[str, Any]]])
    def admin_data(current: Console):
        with database(name) as connection:
            return {label: rows(connection, query) for label, query in tables.items()}

    if name != "identity":
        @app.post("/auth/login", response_model=TokenOut)
        async def login_proxy(payload: LoginProxyIn):
            return await peer("identity", "POST", "/auth/login", json=payload.model_dump())

        @app.get("/auth/me", response_model=UserOut)
        def whoami(current: User):
            return {k: v for k, v in current.items() if k in ("id", "email", "name", "role", "active", "department_id")}

        @app.post("/auth/logout", response_model=MessageOut)
        async def logout_proxy(current: User):
            return await peer("identity", "POST", "/auth/logout", token=current["token"])

    return app
