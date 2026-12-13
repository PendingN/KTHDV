"""Kiểm thử E2E 6 service: phân quyền, luồng xin/duyệt kinh phí công tác, quỹ, báo cáo, Outbox."""

from __future__ import annotations

import json
import os
import secrets
import shutil
import subprocess
import sys
import tempfile
import threading
import time
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any

import httpx
import pymysql
import pytest
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import rsa
from jose import jwt

from python.common import NAMES, ROOT, password_hash, settings

HCM_TZ = timezone(timedelta(hours=7))


def _today_hcm():
    return datetime.now(HCM_TZ).date()


def _php_executable() -> str:
    executable = os.getenv("PHP_EXE") or shutil.which("php")
    if not executable and Path("C:/xampp/php/php.exe").is_file():
        executable = "C:/xampp/php/php.exe"
    if not executable:
        raise RuntimeError("PHP executable not found; set PHP_EXE or install PHP")
    return executable


def _node_executable() -> str:
    executable = shutil.which("node")
    if not executable:
        raise RuntimeError("Node.js executable not found")
    return executable


def _mysql_connect(db_cfg: dict[str, Any], database: str | None = None):
    return pymysql.connect(
        host=db_cfg["host"],
        port=int(db_cfg["port"]),
        user=db_cfg["user"],
        password=db_cfg["password"],
        database=database,
        charset="utf8mb4",
        cursorclass=pymysql.cursors.DictCursor,
        connect_timeout=3,
        read_timeout=10,
        write_timeout=10,
    )


def _mysql_ready(db_cfg: dict[str, Any]) -> bool:
    try:
        conn = _mysql_connect(db_cfg)
        try:
            with conn.cursor() as cur:
                cur.execute("SELECT 1")
                cur.fetchone()
            return True
        finally:
            conn.close()
    except pymysql.MySQLError:
        return False


def _start_mysqld_if_needed(db_cfg: dict[str, Any], log_dir: Path) -> subprocess.Popen | None:
    if _mysql_ready(db_cfg):
        return None
    mysqld = Path("C:/xampp/mysql/bin/mysqld.exe")
    my_ini = Path("C:/xampp/mysql/bin/my.ini")
    if not mysqld.is_file():
        raise RuntimeError("MySQL is unreachable on 127.0.0.1:3306 and XAMPP mysqld.exe was not found")

    args = [str(mysqld)]
    if my_ini.is_file():
        args.append(f"--defaults-file={my_ini.as_posix()}")
    args.append("--standalone")

    log_file = (log_dir / "mysqld.log").open("wb")
    proc = subprocess.Popen(args, cwd=str(mysqld.parent.parent), stdout=log_file, stderr=subprocess.STDOUT)
    proc._kthdv_log_file = log_file  # type: ignore[attr-defined]

    deadline = time.monotonic() + 30.0
    while time.monotonic() < deadline:
        if proc.poll() is not None:
            log_file.close()
            raise RuntimeError(f"mysqld.exe exited early with code {proc.returncode}")
        if _mysql_ready(db_cfg):
            return proc
        time.sleep(0.3)

    _stop_mysqld(proc, db_cfg)
    raise RuntimeError("Timed out waiting for mysqld.exe to accept connections")


def _stop_process(proc: subprocess.Popen | None) -> None:
    if proc is None:
        return
    try:
        if proc.poll() is None:
            proc.terminate()
            try:
                proc.wait(timeout=5)
            except subprocess.TimeoutExpired:
                if os.name == "nt":
                    subprocess.run(["taskkill", "/PID", str(proc.pid), "/T", "/F"], capture_output=True)
                else:
                    proc.kill()
                proc.wait(timeout=5)
    finally:
        log_file = getattr(proc, "_kthdv_log_file", None)
        if log_file is not None and not log_file.closed:
            log_file.close()


def _stop_mysqld(proc: subprocess.Popen | None, db_cfg: dict[str, Any]) -> None:
    if proc is None:
        return
    mysqladmin = Path("C:/xampp/mysql/bin/mysqladmin.exe")
    if mysqladmin.is_file() and proc.poll() is None:
        cmd = [
            str(mysqladmin),
            "-h",
            str(db_cfg["host"]),
            "-P",
            str(db_cfg["port"]),
            "-u",
            str(db_cfg["user"]),
        ]
        if db_cfg["password"]:
            cmd.append(f"-p{db_cfg['password']}")
        cmd.append("shutdown")
        subprocess.run(cmd, capture_output=True, timeout=15)
        try:
            proc.wait(timeout=15)
        except subprocess.TimeoutExpired:
            pass
    _stop_process(proc)


class _ReusableThreadingHTTPServer(ThreadingHTTPServer):
    allow_reuse_address = True
    daemon_threads = True


class _MockTelegram:
    """Máy chủ giả của Telegram Bot API: ghi lại các tin nhắn Recurring gửi ra."""

    def __init__(self) -> None:
        self.messages: list[dict[str, Any]] = []
        mock = self

        class Handler(BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.0"

            def do_POST(self):
                size = int(self.headers.get("Content-Length") or 0)
                mock.messages.append({"path": self.path, **json.loads(self.rfile.read(size) or b"{}")})
                payload = b'{"ok":true}'
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(payload)))
                self.end_headers()
                self.wfile.write(payload)

            def log_message(self, *args):
                pass

        self._server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.url = f"http://127.0.0.1:{self._server.server_address[1]}"
        threading.Thread(target=self._server.serve_forever, daemon=True).start()

    def stop(self) -> None:
        self._server.shutdown()
        self._server.server_close()


class _MockFxProvider:
    """Configurable local HTTP server simulating a third-party FX provider."""

    def __init__(self, effective_on: str) -> None:
        self.effective_on = effective_on
        self.mode = "ok"
        self.seen_api_keys: list[str] = []
        self.calls = 0
        self.port = 0
        self._server: ThreadingHTTPServer | None = None
        self._thread: threading.Thread | None = None
        self.start()

    @property
    def url(self) -> str:
        return f"http://127.0.0.1:{self.port}/v6/latest/USD"

    def _make_handler(self):
        provider = self

        class Handler(BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.0"

            def do_GET(self):
                provider.calls += 1
                api_key = self.headers.get("X-API-Key")
                if api_key:
                    provider.seen_api_keys.append(api_key)

                mode = provider.mode
                if mode == "ok":
                    status = 200
                    body = {
                        "result": "success",
                        "effective_on": provider.effective_on,
                        "time_last_update_utc": "Mon, 19 Oct 2026 00:00:00 +0000",
                        "rates": {
                            "USD": 1,
                            "EUR": 0.92,
                            "JPY": 150,
                            "VND": 25000,
                        },
                    }
                elif mode == "unauthorized_401":
                    status = 401
                    body = {"result": "error", "error-type": "invalid-key"}
                elif mode == "ratelimit_429":
                    status = 429
                    body = {"result": "error", "error-type": "rate-limit"}
                elif mode == "server_error_500":
                    status = 500
                    body = {"result": "error", "error-type": "internal-error"}
                else:
                    status = 502
                    body = {"result": "error", "error-type": f"unknown-mode-{mode}"}

                raw = json.dumps(body).encode("utf-8")
                self.send_response(status)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(raw)))
                self.send_header("Connection", "close")
                self.end_headers()
                self.wfile.write(raw)

            def log_message(self, format: str, *args: Any) -> None:
                pass

        return Handler

    def start(self) -> None:
        if self._server is not None:
            return
        last_err: OSError | None = None
        for _ in range(20):
            try:
                self._server = _ReusableThreadingHTTPServer(("127.0.0.1", self.port), self._make_handler())
                self.port = self._server.server_address[1]
                self._thread = threading.Thread(target=self._server.serve_forever, daemon=True)
                self._thread.start()
                return
            except OSError as exc:
                last_err = exc
                time.sleep(0.1)
        raise RuntimeError(f"Could not start mock FX provider on port {self.port}: {last_err}")

    def stop(self) -> None:
        if self._server is None:
            return
        self._server.shutdown()
        self._server.server_close()
        if self._thread is not None:
            self._thread.join(timeout=5)
        self._server = None
        self._thread = None


@dataclass
class _LiveStack:
    urls: dict[str, str]
    managed: bool
    db_cfg: dict[str, Any]
    db_prefix: str
    internal_key: str
    webhook_secret: str
    private_key_pem: str
    public_key_pem: str
    mock_fx: _MockFxProvider | None = None
    env: dict[str, str] = field(default_factory=dict)
    processes: dict[str, subprocess.Popen] = field(default_factory=dict)
    log_dir: Path | None = None

    def _service_cmd(self, name: str, setup: bool = False) -> list[str]:
        port = 18301 + NAMES.index(name)
        if name in ("identity", "ledger"):
            return [
                sys.executable,
                "-m",
                "uvicorn",
                f"python.{name}.main:app",
                "--host",
                "127.0.0.1",
                "--port",
                str(port),
                "--log-level",
                "warning",
            ]
        if name in ("planning", "recurring"):
            cmd = [_node_executable(), str(ROOT / "javascript" / name / "main.js")]
            return cmd + (["--setup"] if setup else [])
        router = str(ROOT / "php" / name / "index.php")
        php = _php_executable()
        if setup:
            return [php, router, "--setup"]
        return [php, "-d", "date.timezone=Asia/Ho_Chi_Minh", "-S", f"127.0.0.1:{port}", router]

    def wait_for_health(self, name: str, timeout: float = 25.0) -> None:
        url = self.urls[name]
        deadline = time.monotonic() + timeout
        proc = self.processes.get(name)
        last_error: str = ""
        with httpx.Client(timeout=2.0, trust_env=False) as client:
            while time.monotonic() < deadline:
                if proc is not None and proc.poll() is not None:
                    log_text = ""
                    if self.log_dir and (self.log_dir / f"{name}.log").is_file():
                        log_text = (self.log_dir / f"{name}.log").read_text(encoding="utf-8", errors="replace")[-1000:]
                    raise RuntimeError(f"Service {name} exited with {proc.returncode}:\n{log_text}")
                try:
                    resp = client.get(f"{url}/health")
                    if resp.status_code == 200 and resp.json().get("status") == "ok":
                        return
                    last_error = f"{resp.status_code} {resp.text}"
                except Exception as exc:
                    last_error = str(exc)
                time.sleep(0.15)
        raise RuntimeError(f"Service {name} did not become healthy at {url}/health: {last_error}")

    def start_service(self, name: str) -> None:
        assert self.managed and self.log_dir is not None
        if name in self.processes and self.processes[name].poll() is None:
            return
        log_file = (self.log_dir / f"{name}.log").open("ab")
        proc = subprocess.Popen(
            self._service_cmd(name),
            cwd=str(ROOT),
            env=self.env,
            stdout=log_file,
            stderr=subprocess.STDOUT,
        )
        proc._kthdv_log_file = log_file  # type: ignore[attr-defined]
        self.processes[name] = proc
        self.wait_for_health(name)

    def stop_service(self, name: str) -> None:
        assert self.managed
        proc = self.processes.pop(name, None)
        _stop_process(proc)

    def ensure_admin(self, email: str, password: str, name: str = "E2E Admin") -> int:
        if not self.managed:
            raise RuntimeError("Cannot seed admin directly in external stack mode")
        conn = _mysql_connect(self.db_cfg, f"{self.db_prefix}identity")
        try:
            with conn.cursor() as cur:
                cur.execute("SELECT id FROM users WHERE email=%s", (email.lower(),))
                row = cur.fetchone()
                if row:
                    cur.execute("UPDATE users SET role='admin', active=1 WHERE id=%s", (row["id"],))
                    conn.commit()
                    return int(row["id"])
                cur.execute(
                    "INSERT INTO users(email,name,password,role) VALUES(%s,%s,%s,'admin')",
                    (email.lower(), name, password_hash(password)),
                )
                conn.commit()
                return int(cur.lastrowid)
        finally:
            conn.close()


def _generate_rsa_pair() -> tuple[str, str]:
    key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    priv_pem = key.private_bytes(
        encoding=serialization.Encoding.PEM,
        format=serialization.PrivateFormat.PKCS8,
        encryption_algorithm=serialization.NoEncryption(),
    ).decode("utf-8")
    pub_pem = key.public_key().public_bytes(
        encoding=serialization.Encoding.PEM,
        format=serialization.PublicFormat.SubjectPublicKeyInfo,
    ).decode("utf-8")
    return priv_pem, pub_pem


@pytest.fixture(scope="module")
def stack():
    """Boot an isolated live 6-service stack + MySQL + mock FX provider, and tear down cleanly."""
    if os.getenv("E2E_EXTERNAL_STACK") == "1":
        port_base = int(os.getenv("PORT_BASE", "8001"))
        urls = {
            name: os.getenv(f"{name.upper()}_URL", f"http://127.0.0.1:{port_base + idx}").rstrip("/")
            for idx, name in enumerate(NAMES)
        }
        ext_stack = _LiveStack(
            urls=urls,
            managed=False,
            db_cfg={},
            db_prefix=os.getenv("DB_PREFIX", "kthdv_cty_"),
            internal_key=os.getenv("INTERNAL_KEY", ""),
            webhook_secret=os.getenv("FX_WEBHOOK_SECRET", ""),
            private_key_pem="",
            public_key_pem="",
        )
        for name in NAMES:
            ext_stack.wait_for_health(name)
        yield ext_stack
        return

    base_cfg = settings()
    db_cfg = {
        "host": "127.0.0.1" if base_cfg["host"] == "localhost" else base_cfg["host"],
        "port": int(base_cfg["port"]),
        "user": base_cfg["user"],
        "password": base_cfg["password"],
    }
    db_prefix = f"kthdv_e2e_{os.getpid()}_"
    port_base = 18301
    internal_key = secrets.token_urlsafe(24)
    webhook_secret = secrets.token_urlsafe(24)
    fx_api_key = "e2e-fx-provider-key"

    keep_logs = os.getenv("KEEP_E2E_LOGS") == "1"
    tmp_dir = None if keep_logs else tempfile.TemporaryDirectory(prefix="kthdv_e2e_")
    tmp_path = Path(tempfile.mkdtemp(prefix="kthdv_e2e_") if keep_logs else tmp_dir.name)
    mysqld_proc: subprocess.Popen | None = None
    mock_fx: _MockFxProvider | None = None
    mock_tg: _MockTelegram | None = None
    live_stack: _LiveStack | None = None

    try:
        mysqld_proc = _start_mysqld_if_needed(db_cfg, tmp_path)

        priv_pem, pub_pem = _generate_rsa_pair()
        priv_path = tmp_path / "jwt_private.pem"
        pub_path = tmp_path / "jwt_public.pem"
        priv_path.write_text(priv_pem, encoding="utf-8")
        pub_path.write_text(pub_pem, encoding="utf-8")

        mock_fx = _MockFxProvider(effective_on=_today_hcm().isoformat())
        mock_tg = _MockTelegram()

        urls = {name: f"http://127.0.0.1:{port_base + idx}" for idx, name in enumerate(NAMES)}
        env = {
            **os.environ,
            "PYTHONUTF8": "1",
            "HOST": "127.0.0.1",
            "PORT_BASE": str(port_base),
            "DB_HOST": str(db_cfg["host"]),
            "DB_PORT": str(db_cfg["port"]),
            "DB_USER": str(db_cfg["user"]),
            "DB_PASSWORD": str(db_cfg["password"]),
            "DB_PREFIX": db_prefix,
            "INTERNAL_KEY": internal_key,
            "JWT_PRIVATE_KEY_FILE": str(priv_path),
            "JWT_PUBLIC_KEY_FILE": str(pub_path),
            "FX_PROVIDER_URL": mock_fx.url,
            "FX_PROVIDER_API_KEY": fx_api_key,
            "FX_WEBHOOK_SECRET": webhook_secret,
            "IDENTITY_URL": urls["identity"],
            "LEDGER_URL": urls["ledger"],
            "PLANNING_URL": urls["planning"],
            "RECURRING_URL": urls["recurring"],
            "FX_URL": urls["fx"],
            "REPORTING_URL": urls["reporting"],
            "TELEGRAM_BOT_TOKEN": "e2e-bot-token",
            "TELEGRAM_API_URL": mock_tg.url,
            "SMTP_HOST": "",
            "INVOICE_AI": "off",  # không gọi AI thật trong kiểm thử
        }

        live_stack = _LiveStack(
            urls=urls,
            managed=True,
            db_cfg=db_cfg,
            db_prefix=db_prefix,
            internal_key=internal_key,
            webhook_secret=webhook_secret,
            private_key_pem=priv_pem,
            public_key_pem=pub_pem,
            mock_fx=mock_fx,
            env=env,
            log_dir=tmp_path,
        )

        # Ensure PHP schemas are created before starting php -S workers.
        for php_service in ("fx", "reporting"):
            subprocess.run(
                live_stack._service_cmd(php_service, setup=True),
                cwd=str(ROOT),
                env=env,
                check=True,
                capture_output=True,
                text=True,
            )

        for name in NAMES:
            live_stack.start_service(name)

        live_stack.telegram = mock_tg
        yield live_stack
    finally:
        if live_stack is not None:
            for name in reversed(NAMES):
                live_stack.stop_service(name)
        if mock_fx is not None:
            mock_fx.stop()
        if mock_tg is not None:
            mock_tg.stop()

        if _mysql_ready(db_cfg):
            conn = _mysql_connect(db_cfg)
            try:
                with conn.cursor() as cur:
                    for name in NAMES:
                        cur.execute(f"DROP DATABASE IF EXISTS `{db_prefix}{name}`")
                conn.commit()
            finally:
                conn.close()

        _stop_mysqld(mysqld_proc, db_cfg)
        if tmp_dir is not None:
            tmp_dir.cleanup()
        else:
            print("E2E logs:", tmp_path)


def _ensure_staff(stack: _LiveStack, email: str, name: str, role: str, dept_code: str | None,
                  password: str = "Passw0rd123!") -> str:
    """Tạo nhân sự với vai trò/phòng ban trực tiếp trong DB rồi đăng nhập, trả về access token."""
    conn = _mysql_connect(stack.db_cfg, f"{stack.db_prefix}identity")
    try:
        with conn.cursor() as cur:
            dept_id = None
            if dept_code:
                cur.execute("SELECT id FROM departments WHERE code=%s", (dept_code,))
                dept_id = cur.fetchone()["id"]
            cur.execute("SELECT id FROM users WHERE email=%s", (email,))
            if not cur.fetchone():
                cur.execute("INSERT INTO users(email,name,password,role,department_id) VALUES(%s,%s,%s,%s,%s)",
                            (email, name, password_hash(password), role, dept_id))
        conn.commit()
    finally:
        conn.close()
    with _client() as client:
        login = client.post(f"{stack.urls['identity']}/auth/login", json={"email": email, "password": password})
        assert login.status_code == 200, login.text
        return login.json()["access_token"]


def _auth(token: str) -> dict[str, str]:
    return {"Authorization": f"Bearer {token}"}


def _client() -> httpx.Client:
    return httpx.Client(timeout=15.0, trust_env=False)


def _register_and_login(
    client: httpx.Client,
    stack: _LiveStack,
    email: str,
    name: str,
    password: str = "Passw0rd123!",
) -> tuple[dict[str, Any], str]:
    reg = client.post(
        f"{stack.urls['identity']}/users",
        json={"email": email, "name": name, "password": password},
    )
    assert reg.status_code == 201, reg.text
    login = client.post(
        f"{stack.urls['identity']}/auth/login",
        json={"email": email, "password": password},
    )
    assert login.status_code == 200, login.text
    return reg.json(), login.json()["access_token"]


def test_all_services_health_and_openapi_contracts(stack: _LiveStack) -> None:
    with _client() as client:
        for name in NAMES:
            base = stack.urls[name]
            trace_id = f"e2e-trace-{name}-01"

            health = client.get(f"{base}/health", headers={"X-Request-ID": trace_id})
            assert health.status_code == 200, f"{name} /health failed: {health.text}"
            assert health.json()["status"] == "ok"
            assert health.json()["service"] == name
            assert health.headers.get("X-Request-ID") == trace_id

            openapi = client.get(f"{base}/openapi.json")
            assert openapi.status_code == 200, f"{name} /openapi.json failed: {openapi.text}"
            spec = openapi.json()
            assert isinstance(spec.get("paths"), dict) and len(spec["paths"]) > 0
            assert openapi.headers.get("X-Request-ID")

            docs = client.get(f"{base}/docs")
            assert docs.status_code == 200, f"{name} /docs failed: {docs.status_code}"
            assert "text/html" in docs.headers.get("content-type", "")
            assert "<html" in docs.text.lower()
            assert docs.headers.get("X-Request-ID")



@pytest.fixture(scope="module")
def staff(stack: _LiveStack) -> dict[str, str]:
    if not stack.managed:
        pytest.skip("Cần stack được quản lý để tạo nhân sự trong DB")
    with _client() as client:
        assert client.get(f"{stack.urls['identity']}/departments").status_code == 200  # tạo phòng ban mặc định
    pid = os.getpid()
    people = {
        "employee": ("employee", "KD"), "employee2": ("employee", "KD"), "manager": ("manager", "KD"),
        "other_manager": ("manager", "KTH"), "accountant": ("accountant", "KT"), "director": ("director", "BGD"),
        "chief": ("chief", "KT"), "admin": ("admin", None),
    }
    return {key: _ensure_staff(stack, f"{key}.{pid}@congty.test", key.title(), role, dept)
            for key, (role, dept) in people.items()}


def _department_id(stack: _LiveStack, code: str) -> int:
    with _client() as client:
        return next(d["id"] for d in client.get(f"{stack.urls['identity']}/departments").json() if d["code"] == code)


def _category(client, stack, token, code) -> int:
    cats = client.get(f"{stack.urls['ledger']}/categories", headers=_auth(token)).json()
    return next(c["id"] for c in cats if c["code"] == code)


def _fund(client, stack, token, kind) -> dict:
    funds = client.get(f"{stack.urls['ledger']}/funds", headers=_auth(token)).json()
    return next(f for f in funds if f["kind"] == kind)


PNG = "data:image/png;base64,iVBORw0KGgo="


def _request_body(**changes):
    body = {"kind": "purchase", "content": "Mua máy in cho phòng Kinh doanh", "amount": "6500000", "password": "Passw0rd123!"}
    body.update(changes)
    return body


def _dispatch(client, stack):
    resp = client.post(f"{stack.urls['ledger']}/internal/dispatch", headers={"X-Service-Key": stack.internal_key})
    assert resp.status_code == 200, resp.text
    return resp.json()


def test_roles_and_access_control(stack: _LiveStack, staff) -> None:
    with _client() as client:
        emp, acc = _auth(staff["employee"]), _auth(staff["accountant"])
        me = client.get(f"{stack.urls['planning']}/auth/me", headers=emp).json()
        assert me["role"] == "employee" and me["department_id"] == _department_id(stack, "KD")
        # Nhân viên thấy tên quỹ để chọn nhưng không thấy số dư, không ghi sổ, không xem báo cáo.
        funds = client.get(f"{stack.urls['ledger']}/funds", headers=emp).json()
        assert funds and all(f["balance_minor"] == 0 for f in funds)
        assert client.get(f"{stack.urls['ledger']}/transactions", headers=emp).status_code == 403
        bad = client.post(f"{stack.urls['ledger']}/transactions", headers=emp, json={
            "fund_id": funds[0]["id"], "category_id": 1, "kind": "income", "amount": "1000", "occurred_on": "2026-12-01"})
        assert bad.status_code == 403
        today = _today_hcm().isoformat()
        assert client.get(f"{stack.urls['reporting']}/reports?start={today}&end={today}", headers=emp).status_code == 403
        assert client.get(f"{stack.urls['recurring']}/subscriptions", headers=emp).status_code == 403
        # Trang quản trị chỉ dành cho admin; kế toán làm việc ở cổng giao diện.
        assert client.get(f"{stack.urls['ledger']}/admin/data", headers=acc).status_code == 403
        assert client.get(f"{stack.urls['planning']}/admin/actions", headers=acc).status_code == 403
        assert client.get(f"{stack.urls['identity']}/admin/data", headers=acc).status_code == 403
        assert client.get(f"{stack.urls['ledger']}/admin/data", headers=emp).status_code == 403
        # Không ai tự đăng ký được: chỉ admin cấp tài khoản, tài khoản mới luôn là nhân viên.
        new_user = {"email": f"capmoi.{os.getpid()}@congty.test", "name": "Nhân viên mới", "password": "Passw0rd123!",
                    "department_id": _department_id(stack, "KTH")}
        assert client.post(f"{stack.urls['identity']}/users", json=new_user).status_code == 401
        assert client.post(f"{stack.urls['identity']}/users", headers=emp, json=new_user).status_code == 403
        reg = client.post(f"{stack.urls['identity']}/users", headers=_auth(staff["admin"]), json=new_user)
        assert reg.status_code == 201 and reg.json()["role"] == "employee"


def test_request_approval_payment_and_settlement(stack: _LiveStack, staff) -> None:
    today = _today_hcm()
    kd = _department_id(stack, "KD")
    with _client() as client:
        acc, emp, mgr = _auth(staff["accountant"]), _auth(staff["employee"]), _auth(staff["manager"])
        L, P = stack.urls["ledger"], stack.urls["planning"]
        bank, cash = _fund(client, stack, staff["accountant"], "bank"), _fund(client, stack, staff["accountant"], "cash")
        revenue = _category(client, stack, staff["accountant"], "REVENUE")
        travel = _category(client, stack, staff["accountant"], "TRAVEL")

        # Nạp quỹ: Idempotency-Key gửi hai lần chỉ ghi một phiếu.
        income = {"fund_id": bank["id"], "category_id": revenue, "kind": "income", "amount": "500000000",
                  "occurred_on": today.isoformat(), "note": "Thu tiền hợp đồng"}
        key = {"Idempotency-Key": f"thu-{os.getpid()}"}
        first = client.post(f"{L}/transactions", headers={**acc, **key}, json=income)
        again = client.post(f"{L}/transactions", headers={**acc, **key}, json=income)
        assert first.status_code == 201 and again.json()["id"] == first.json()["id"]
        assert client.post(f"{L}/transfers", headers=acc, json={
            "from_fund": bank["id"], "to_fund": cash["id"], "amount": "100000000", "occurred_on": today.isoformat()}).status_code == 201
        # Chi không ghi phòng ban hoặc vượt số dư bị chặn.
        no_dept = client.post(f"{L}/transactions", headers=acc, json={**income, "kind": "expense", "category_id": travel})
        assert no_dept.status_code == 422
        too_much = client.post(f"{L}/transactions", headers=acc, json={
            "fund_id": cash["id"], "category_id": travel, "department_id": kd, "kind": "expense",
            "amount": "999999999", "occurred_on": today.isoformat()})
        assert too_much.status_code == 409

        budget = client.post(f"{P}/budgets", headers=acc, json={
            "name": "Công tác phí KD", "department_id": kd, "category_id": travel, "limit_amount": "10000000",
            "start_on": today.isoformat(), "end_on": (today + timedelta(days=90)).isoformat(), "threshold": 80})
        assert budget.status_code == 201, budget.text
        assert client.post(f"{P}/budgets", headers=emp, json={}).status_code == 403

        # Kiểm tra thông tin khi gửi đơn: 3 ô bắt buộc, mật khẩu đúng, tệp đính kèm hợp lệ.
        for changes in ({"password": "sai-mat-khau"}, {"content": "Mua"}, {"amount": "0"}, {"kind": "abc"},
                        {"attachment": "data:text/html;base64,PGI+"}):
            assert client.post(f"{P}/requests", headers=emp, json=_request_body(**changes)).status_code == 422
        created = client.post(f"{P}/requests", headers=emp, json=_request_body(kind="travel", content="Công tác Đà Nẵng gặp khách hàng",
                                                                              attachment=PNG, attachment_name="bao-gia.png", evidence=PNG))
        assert created.status_code == 201, created.text
        req = created.json()
        assert req["status"] == "pending_manager" and int(req["amount_minor"]) == 6500000 and req["has_attachment"] == 1
        rid = req["id"]
        assert client.get(f"{P}/requests/{rid}/attachment", headers=mgr).json()["file"] == PNG
        assert client.get(f"{P}/requests/{rid}/attachment", headers=_auth(staff["other_manager"])).status_code == 403

        # Chỉ trưởng phòng đúng phòng được duyệt; mỗi lần duyệt phải nhập lại mật khẩu.
        assert client.post(f"{P}/requests/{rid}/approve", headers=_auth(staff["other_manager"]), json={"password": "Passw0rd123!"}).status_code == 403
        assert client.post(f"{P}/requests/{rid}/approve", headers=emp, json={"password": "Passw0rd123!"}).status_code == 403
        assert client.post(f"{P}/requests/{rid}/approve", headers=mgr, json={"password": "sai-mat-khau"}).status_code == 422
        assert [r["id"] for r in client.get(f"{P}/requests?scope=approve", headers=mgr).json()] == [rid]
        detail = client.get(f"{P}/requests/{rid}", headers=mgr).json()
        assert detail["can_approve"] is True
        budget_check = next(c for c in detail["checks"] if c["label"].startswith("Ngân sách"))
        assert budget_check["ok"] is True, detail["checks"]
        step = client.post(f"{P}/requests/{rid}/approve", headers=mgr, json={"comment": "Đồng ý", "password": "Passw0rd123!", "evidence": PNG})
        assert step.status_code == 200 and step.json()["status"] == "approved"  # dưới 20 triệu: trưởng phòng duyệt là đủ
        assert client.get(f"{P}/requests?scope=pay", headers=mgr).status_code == 403
        assert rid in [r["id"] for r in client.get(f"{P}/requests?scope=pay", headers=acc).json()]

        # Chi tiền: Planning gọi Ledger kèm Idempotency-Key cố định.
        assert client.post(f"{P}/requests/{rid}/pay", headers=mgr, json={"fund_id": cash["id"], "password": "Passw0rd123!"}).status_code == 403
        paid = client.post(f"{P}/requests/{rid}/pay", headers=acc, json={"fund_id": cash["id"], "password": "Passw0rd123!", "evidence": PNG})
        assert paid.status_code == 200, paid.text
        assert paid.json()["status"] == "paid" and paid.json()["pay_tx_id"]
        assert client.post(f"{P}/requests/{rid}/pay", headers=acc, json={"fund_id": cash["id"], "password": "Passw0rd123!"}).status_code == 409
        assert client.post(f"{P}/requests/{rid}/cancel", headers=emp, json={"password": "Passw0rd123!"}).status_code == 409
        assert _fund(client, stack, staff["accountant"], "cash")["balance_minor"] == 100000000 - 6500000

        # Quyết toán theo chứng từ: thực chi 7 triệu, công ty chi bổ sung 500 nghìn.
        assert client.post(f"{P}/requests/{rid}/settle", headers=acc, json={"actual_amount": "7000000", "password": "sai-mat-khau"}).status_code == 422
        done = client.post(f"{P}/requests/{rid}/settle", headers=acc, json={"actual_amount": "7000000", "note": "5 hóa đơn", "password": "Passw0rd123!"})
        assert done.status_code == 200, done.text
        assert done.json()["status"] == "settled"
        assert _fund(client, stack, staff["accountant"], "cash")["balance_minor"] == 100000000 - 7000000
        history = client.get(f"{P}/requests/{rid}", headers=emp).json()["events"]
        assert [e["action"] for e in history] == ["submit", "approve", "pay", "settle"]
        assert all(e["ip"] == "127.0.0.1" for e in history)
        manager_event = history[1]
        assert manager_event["has_screenshot"] == 1 and "image" not in manager_event
        shot = client.get(f"{P}/request-events/{manager_event['id']}/screenshot", headers=acc)
        assert shot.status_code == 200 and shot.json()["image"].startswith("data:image/png")
        assert client.get(f"{P}/request-events/{manager_event['id']}/screenshot", headers=emp).status_code == 403

        # Outbox -> Planning tính lại ngân sách phòng KD: 7/10 triệu.
        _dispatch(client, stack)
        budgets = client.get(f"{P}/budgets", headers=mgr).json()
        assert int(budgets[0]["spent_minor"]) == 7000000
        # Chi thêm 2 triệu -> 90%, vượt ngưỡng 80% -> trưởng phòng nhận cảnh báo.
        assert client.post(f"{L}/transactions", headers=acc, json={
            "fund_id": cash["id"], "category_id": travel, "department_id": kd, "kind": "expense",
            "amount": "2000000", "occurred_on": today.isoformat(), "note": "Vé máy bay"}).status_code == 201
        _dispatch(client, stack)
        notes = client.get(f"{stack.urls['recurring']}/notifications", headers=mgr).json()
        assert any("Ngân sách" in n["message"] for n in notes), notes
        emp_notes = client.get(f"{stack.urls['recurring']}/notifications", headers=emp).json()
        assert any(f"DN-{rid}" in n["message"] for n in emp_notes)

        # Báo cáo: kế toán xem toàn công ty, trưởng phòng chỉ phòng mình.
        q = f"start={today.isoformat()}&end={(today + timedelta(days=1)).isoformat()}"
        report = client.get(f"{stack.urls['reporting']}/reports?{q}", headers=acc).json()
        assert int(report["totals"]["income_minor"]) >= 500000000
        assert any(d["department_id"] == kd for d in report["by_department"])
        mine = client.get(f"{stack.urls['reporting']}/reports?{q}", headers=mgr).json()
        assert mine["department_id"] == kd and int(mine["totals"]["income_minor"]) == 0
        dash = client.get(f"{stack.urls['reporting']}/dashboard?{q}", headers=_auth(staff["director"])).json()
        assert dash["fund_total_minor"] > 0
        cmp = client.get(f"{stack.urls['reporting']}/compare?{q}&previous_start=2026-01-01&previous_end=2026-01-31", headers=acc)
        assert cmp.status_code == 200 and "by_department" in cmp.json()["current"]


def test_director_step_reject_and_cancel(stack: _LiveStack, staff) -> None:
    P = stack.urls["planning"]
    with _client() as client:
        emp2, mgr, acc, dr = (_auth(staff[k]) for k in ("employee2", "manager", "accountant", "director"))
        big = client.post(f"{P}/requests", headers=emp2, json=_request_body(kind="travel", content="Công tác Singapore hội chợ", amount="35000000"))
        assert big.status_code == 201, big.text
        rid = big.json()["id"]
        assert big.json()["status"] == "pending_director"  # quy tắc mặc định: từ 20 triệu giám đốc duyệt (chỉ 1 người duyệt)
        assert client.post(f"{P}/requests/{rid}/approve", headers=mgr, json={"password": "Passw0rd123!"}).status_code == 403
        assert client.post(f"{P}/requests/{rid}/approve", headers=acc, json={"password": "Passw0rd123!"}).status_code == 403
        assert [r["id"] for r in client.get(f"{P}/requests?scope=approve", headers=dr).json()] == [rid]
        assert client.post(f"{P}/requests/{rid}/approve", headers=dr, json={"password": "Passw0rd123!"}).json()["status"] == "approved"
        cancelled = client.post(f"{P}/requests/{rid}/cancel", headers=emp2, json={"password": "Passw0rd123!"})
        assert cancelled.json()["status"] == "cancelled"

        other = client.post(f"{P}/requests", headers=emp2, json=_request_body(kind="entertain", content="Tiếp khách hàng ABC"))
        oid = other.json()["id"]
        assert client.post(f"{P}/requests/{oid}/reject", headers=mgr, json={"comment": "Ko", "password": "Passw0rd123!"}).status_code == 422
        rejected = client.post(f"{P}/requests/{oid}/reject", headers=mgr, json={"comment": "Chưa cần thiết trong quý này", "password": "Passw0rd123!"})
        assert rejected.json()["status"] == "rejected"
        late = client.post(f"{P}/requests/{oid}/approve", headers=dr, json={"password": "Passw0rd123!"})
        assert late.status_code == 409 and "từ chối" in late.json()["detail"]  # báo rõ ai đã xử lý trước

        # Trưởng phòng tự xin thì giám đốc duyệt.
        own = client.post(f"{P}/requests", headers=mgr, json=_request_body(content="Mua bàn ghế phòng họp KD"))
        assert own.json()["status"] == "pending_director"


def test_approval_rules_and_chief_accountant(stack: _LiveStack, staff) -> None:
    """Admin đặt quy tắc theo mức tiền; mức cao cần kế toán trưởng ký sau người duyệt."""
    P = stack.urls["planning"]
    pw = {"password": "Passw0rd123!"}
    with _client() as client:
        emp, mgr, dr, acc, chief, admin = (_auth(staff[k]) for k in ("employee", "manager", "director", "accountant", "chief", "admin"))
        assert [int(r["min_amount_minor"]) for r in client.get(f"{P}/approval-rules", headers=emp).json()] == [0, 20000000, 50000000]
        assert client.post(f"{P}/approval-rules", headers=acc, json={"min_amount": "5000000", "approver": "director"}).status_code == 403
        assert client.post(f"{P}/approval-rules", headers=admin, json={"min_amount": "5000000", "approver": "boss"}).status_code == 422
        rule = client.post(f"{P}/approval-rules", headers=admin, json={"min_amount": "5000000", "approver": "manager", "need_chief": True})
        assert rule.status_code == 201, rule.text
        try:
            small = client.post(f"{P}/requests", headers=emp, json=_request_body(content="Mua màn hình cho phòng KD", amount="6000000")).json()
            assert small["status"] == "pending_manager" and small["need_chief"] == 1
            assert client.post(f"{P}/requests/{small['id']}/approve", headers=mgr, json=pw).json()["status"] == "pending_chief"
            assert client.post(f"{P}/requests/{small['id']}/approve", headers=acc, json=pw).status_code == 403
            assert small["id"] in [r["id"] for r in client.get(f"{P}/requests?scope=approve", headers=chief).json()]
            assert client.post(f"{P}/requests/{small['id']}/approve", headers=chief, json=pw).json()["status"] == "approved"
            events = client.get(f"{P}/requests/{small['id']}", headers=acc).json()["events"]
            assert [e["actor_role"] for e in events] == ["employee", "manager", "chief"]
        finally:
            assert client.delete(f"{P}/approval-rules/{rule.json()['id']}", headers=admin).status_code == 200
        big = client.post(f"{P}/requests", headers=emp, json=_request_body(content="Mua máy chủ cho phòng KD", amount="60000000")).json()
        assert big["status"] == "pending_director" and big["need_chief"] == 1
        assert client.post(f"{P}/requests/{big['id']}/approve", headers=dr, json=pw).json()["status"] == "pending_chief"


def test_many_users_queue_claims_bulk_and_conflicts(stack: _LiveStack, staff) -> None:
    """Nhiều kế toán, nhiều nhân viên: nhận đơn, chi trùng, duyệt hàng loạt, tra cứu, đơn treo, phòng không có trưởng phòng."""
    import concurrent.futures
    P = stack.urls["planning"]
    pw = {"password": "Passw0rd123!"}
    acc2 = _ensure_staff(stack, f"acc2.{os.getpid()}@congty.test", "Ke Toan Hai", "accountant", "KT")
    hcns = _ensure_staff(stack, f"hcns.{os.getpid()}@congty.test", "Nhan Vien HCNS", "employee", "HCNS")
    with _client() as client:
        emp, emp2, mgr, acc, dr = (_auth(staff[k]) for k in ("employee", "employee2", "manager", "accountant", "director"))
        a2 = _auth(acc2)
        # Duyệt hàng loạt: 3 đơn, nhập mật khẩu 1 lần.
        ids = [client.post(f"{P}/requests", headers=e, json=_request_body(content=f"Mua văn phòng phẩm đợt {i}", amount=str(1000000 + i))).json()["id"]
               for i, e in enumerate((emp, emp2, emp))]
        assert client.post(f"{P}/requests/bulk", headers=mgr, json={"action": "approve", "ids": ids, "password": "sai"}).status_code == 422
        bulk = client.post(f"{P}/requests/bulk", headers=mgr, json={"action": "approve", "ids": ids, **pw}).json()
        assert [d["status"] for d in bulk["done"]] == ["approved"] * 3 and bulk["failed"] == []
        again = client.post(f"{P}/requests/bulk", headers=mgr, json={"action": "approve", "ids": ids[:1], **pw}).json()
        assert again["failed"] and "đã được" in again["failed"][0]["detail"]
        # Nhận đơn: kế toán 2 không nhận chồng được, thấy ai đang xử lý.
        assert client.post(f"{P}/requests/{ids[0]}/claim", headers=acc, json={}).status_code == 200
        taken = client.post(f"{P}/requests/{ids[0]}/claim", headers=a2, json={})
        assert taken.status_code == 409 and "Accountant" in taken.json()["detail"]
        queue = {r["id"]: r for r in client.get(f"{P}/requests?scope=pay", headers=a2).json()}
        assert queue[ids[0]]["assignee_name"] == "Accountant"
        # Hai kế toán bấm chi cùng lúc: chỉ một phiếu chi, người sau được báo ai đã chi.
        topup = client.post(f"{stack.urls['ledger']}/transactions", headers=acc, json={
            "fund_id": _fund(client, stack, staff["accountant"], "cash")["id"], "category_id": _category(client, stack, staff["accountant"], "OTHER_INCOME"),
            "kind": "income", "amount": "50000000", "occurred_on": _today_hcm().isoformat(), "note": "Nạp quỹ thử nghiệm"})
        assert topup.status_code == 201, topup.text
        cash = _fund(client, stack, staff["accountant"], "cash")
        def pay(token):
            with _client() as c:
                return c.post(f"{P}/requests/{ids[1]}/pay", headers=_auth(token), json={"fund_id": cash["id"], **pw})
        with concurrent.futures.ThreadPoolExecutor(2) as pool:
            results = list(pool.map(pay, [staff["accountant"], acc2]))
        assert sorted(r.status_code for r in results) == [200, 409], [r.text for r in results]
        assert "chi tiền" in next(r for r in results if r.status_code == 409).json()["detail"]
        assert _fund(client, stack, staff["accountant"], "cash")["balance_minor"] == cash["balance_minor"] - 1000001
        # Chi hàng loạt phần còn lại.
        rest = client.post(f"{P}/requests/bulk", headers=a2, json={"action": "pay", "ids": [ids[0], ids[2]], "fund_id": cash["id"], **pw}).json()
        assert len(rest["done"]) == 2
        # Tra cứu có lọc + phân trang ở máy chủ.
        found = client.get(f"{P}/requests?scope=all&page=1&size=2&q=văn phòng phẩm", headers=acc).json()
        assert found["total"] >= 3 and len(found["items"]) == 2
        assert client.get(f"{P}/requests?scope=all&page=1&q=DN-{ids[0]}", headers=acc).json()["items"][0]["id"] == ids[0]
        only_kd = client.get(f"{P}/requests?scope=all&page=1&size=100&status=paid", headers=mgr).json()["items"]
        assert only_kd and all(r["status"] == "paid" and r["department_id"] == _department_id(stack, "KD") for r in only_kd)
        # Nhân viên thấy đơn đang chờ ai.
        mine = client.get(f"{P}/requests?scope=mine", headers=emp).json()
        assert any(r["waiting_on"] and r["waiting_on"]["role"].startswith("Người đề nghị") for r in mine if r["status"] == "paid")
        # Phòng chưa có trưởng phòng: đơn chuyển thẳng giám đốc.
        orphan = client.post(f"{P}/requests", headers=_auth(hcns), json=_request_body(content="Mua giấy in phòng HCNS", amount="500000")).json()
        assert orphan["status"] == "pending_director" and orphan["approver_level"] == "director"
        # Đơn trùng được cảnh báo cho người duyệt.
        dup = client.post(f"{P}/requests", headers=emp, json=_request_body(content="Mua văn phòng phẩm đợt 0", amount="1000000")).json()
        checks = client.get(f"{P}/requests/{dup['id']}", headers=mgr).json()["checks"]
        assert any(c["label"] == "Đơn tương tự" for c in checks)
        # Đơn treo: nhắc người duyệt (đẩy lùi thời gian để giả lập 3 ngày).
        conn = _mysql_connect(stack.db_cfg, f"{stack.db_prefix}planning")
        try:
            with conn.cursor() as cur:
                cur.execute("UPDATE requests SET updated_at=NOW() - INTERVAL 3 DAY WHERE id=%s", (dup["id"],))
            conn.commit()
        finally:
            conn.close()
        assert dup["id"] in [r["id"] for r in client.get(f"{P}/requests?scope=approve", headers=dr).json()]  # giám đốc thấy để duyệt thay
        remind = client.post(f"{P}/internal/requests/remind", headers={"X-Service-Key": stack.internal_key})
        assert remind.status_code == 200 and remind.json()["reminded"] >= 1
        notes = client.get(f"{stack.urls['recurring']}/notifications", headers=mgr).json()
        assert any(n["message"].startswith(f"Nhắc: DN-{dup['id']}") for n in notes)


def test_session_revocation_reaches_every_service(stack: _LiveStack, staff) -> None:
    """Khóa tài khoản, đổi vai trò, đăng xuất có hiệu lực ngay ở Ledger (Python), Planning/Recurring (Node), Reporting (PHP)."""
    I, L, P, R = (stack.urls[k] for k in ("identity", "ledger", "planning", "reporting"))
    pid, today = os.getpid(), _today_hcm().isoformat()
    admin = _auth(staff["admin"])

    def user_id(email):
        return next(u["id"] for u in client.get(f"{I}/users", headers=admin).json() if u["email"] == email)

    with _client() as client:
        # Token chỉ dùng sau khi bị khóa, nên service khác chưa từng nhớ phiên này.
        locked = _auth(_ensure_staff(stack, f"khoa.{pid}@congty.test", "Ke Toan Bi Khoa", "accountant", "KT"))
        assert client.patch(f"{I}/users/{user_id(f'khoa.{pid}@congty.test')}", headers=admin, json={"active": False}).status_code == 200
        for url in (f"{L}/funds", f"{P}/requests?scope=pay", f"{stack.urls['recurring']}/notifications",
                    f"{R}/reports?start={today}&end={today}"):
            assert client.get(url, headers=locked).status_code == 401, url
        # Hạ quyền kế toán xuống nhân viên: không ghi sổ được nữa dù JWT cũ vẫn ghi role accountant.
        email = f"hacap.{pid}@congty.test"
        demoted = _auth(_ensure_staff(stack, email, "Ke Toan Ha Cap", "accountant", "KT"))
        assert client.patch(f"{I}/users/{user_id(email)}", headers=admin, json={"role": "employee"}).status_code == 200
        assert client.get(f"{L}/transactions", headers=demoted).status_code == 401  # đổi vai trò buộc đăng nhập lại
        fresh = client.post(f"{I}/auth/login", json={"email": email, "password": "Passw0rd123!"}).json()["access_token"]
        assert client.get(f"{L}/transactions", headers=_auth(fresh)).status_code == 403
        # Đăng xuất: token không dùng được ở service khác.
        out = _auth(_ensure_staff(stack, f"dangxuat.{pid}@congty.test", "Dang Xuat", "accountant", "KT"))
        assert client.post(f"{I}/auth/logout", headers=out).status_code == 200
        assert client.get(f"{L}/funds", headers=out).status_code == 401


def test_separation_of_duties_audit_ip_and_ledger_guards(stack: _LiveStack, staff) -> None:
    """Kế toán không tự chi đơn của mình; KT trưởng xem số dư; IP trong nhật ký không giả được; quỹ không âm."""
    import concurrent.futures
    L, P = stack.urls["ledger"], stack.urls["planning"]
    pid, today = os.getpid(), _today_hcm().isoformat()
    pw = {"password": "Passw0rd123!"}
    with _client() as client:
        acc, dr, chief, emp = (_auth(staff[k]) for k in ("accountant", "director", "chief", "employee"))
        other = _auth(_ensure_staff(stack, f"acc3.{pid}@congty.test", "Ke Toan Ba", "accountant", "KT"))
        cash = _fund(client, stack, staff["accountant"], "cash")
        income_cat = _category(client, stack, staff["accountant"], "OTHER_INCOME")
        assert client.post(f"{L}/transactions", headers=acc, json={
            "fund_id": cash["id"], "category_id": income_cat, "kind": "income", "amount": "5000000",
            "occurred_on": today, "note": "Nạp quỹ"}).status_code == 201

        # Kế toán gửi đơn của mình: được duyệt, nhưng chính mình không chi, không quyết toán được.
        own = client.post(f"{P}/requests", headers=acc, json=_request_body(content="Kế toán mua sổ sách", amount="300000")).json()
        assert client.post(f"{P}/requests/{own['id']}/approve", headers=dr, json=pw).json()["status"] == "approved"
        self_pay = client.post(f"{P}/requests/{own['id']}/pay", headers=acc, json={"fund_id": cash["id"], **pw})
        assert self_pay.status_code == 403 and "chính mình" in self_pay.json()["detail"]
        bulk = client.post(f"{P}/requests/bulk", headers=acc, json={"action": "pay", "ids": [own["id"]], "fund_id": cash["id"], **pw}).json()
        assert bulk["done"] == [] and bulk["failed"][0]["id"] == own["id"]
        assert client.post(f"{P}/requests/{own['id']}/pay", headers=other, json={"fund_id": cash["id"], **pw}).status_code == 200
        assert client.post(f"{P}/requests/{own['id']}/settle", headers=acc, json={"actual_amount": "300000", **pw}).status_code == 403
        assert client.post(f"{P}/requests/{own['id']}/settle", headers=other, json={"actual_amount": "300000", **pw}).status_code == 200

        # Kế toán trưởng thuộc bộ phận tài chính: thấy số dư và sổ quỹ.
        chief_funds = {f["id"]: f["balance_minor"] for f in client.get(f"{L}/funds", headers=chief).json()}
        assert chief_funds[cash["id"]] > 0
        assert client.get(f"{L}/transactions", headers=chief).status_code == 200
        dash = client.get(f"{stack.urls['reporting']}/dashboard?start={today}&end={today}", headers=chief).json()
        assert dash["fund_total_minor"] > 0

        # IP trong nhật ký: header do trình duyệt tự đặt bị bỏ qua; chỉ proxy có khóa nội bộ mới báo IP thay.
        spoof = client.post(f"{P}/requests", headers={**emp, "X-Forwarded-For": "8.8.8.8", "X-Client-IP": "9.9.9.9"},
                            json=_request_body(content="Thử IP giả trong nhật ký", amount="1000")).json()
        proxied = client.post(f"{P}/requests", headers={**emp, "X-Client-IP": "10.1.2.3", "X-Proxy-Key": stack.internal_key},
                              json=_request_body(content="Thử IP qua cổng giao diện", amount="1000")).json()
        ips = [client.get(f"{P}/requests/{r['id']}", headers=emp).json()["events"][0]["ip"] for r in (spoof, proxied)]
        assert ips == ["127.0.0.1", "10.1.2.3"]
        for r in (spoof, proxied):
            client.post(f"{P}/requests/{r['id']}/cancel", headers=emp, json=pw)

        # Số trang quá lớn không làm hỏng câu SQL.
        assert client.get(f"{P}/requests?scope=all&page=100000000000000000000", headers=acc).status_code == 200

        # Hủy hoặc điều chỉnh phiếu thu không được làm quỹ âm.
        fund = client.post(f"{L}/funds", headers=acc, json={"name": f"Quỹ thử {pid}", "kind": "other"}).json()
        receipt = client.post(f"{L}/transactions", headers=acc, json={
            "fund_id": fund["id"], "category_id": income_cat, "kind": "income", "amount": "1000000",
            "occurred_on": today, "note": "Thu thử"}).json()
        assert client.post(f"{L}/transfers", headers=acc, json={
            "from_fund": fund["id"], "to_fund": cash["id"], "amount": "600000", "occurred_on": today}).status_code == 201
        assert client.post(f"{L}/transactions/{receipt['id']}/reverse", headers=acc).status_code == 409
        smaller = {"fund_id": fund["id"], "category_id": income_cat, "kind": "income", "occurred_on": today, "note": "Sửa số thu"}
        assert client.post(f"{L}/transactions/{receipt['id']}/adjust", headers=acc, json={**smaller, "amount": "500000"}).status_code == 409
        assert client.post(f"{L}/transactions/{receipt['id']}/adjust", headers=acc, json={**smaller, "amount": "700000"}).status_code == 200
        assert {f["id"]: f["balance_minor"] for f in client.get(f"{L}/funds", headers=acc).json()}[fund["id"]] == 100000

        # Điều chuyển ngược chiều cùng lúc: khóa theo thứ tự id nên không deadlock.
        bank = _fund(client, stack, staff["accountant"], "bank")
        assert client.post(f"{L}/transactions", headers=acc, json={
            "fund_id": bank["id"], "category_id": income_cat, "kind": "income", "amount": "100",
            "occurred_on": today, "note": "Nạp quỹ"}).status_code == 201
        def move(pair):
            with _client() as c:
                return c.post(f"{L}/transfers", headers=acc, json={"from_fund": pair[0], "to_fund": pair[1], "amount": "1", "occurred_on": today}).status_code
        with concurrent.futures.ThreadPoolExecutor(8) as pool:
            codes = list(pool.map(move, [(cash["id"], bank["id"]), (bank["id"], cash["id"])] * 6))
        assert codes == [201] * 12, codes


def test_recurring_company_costs(stack: _LiveStack, staff) -> None:
    today = _today_hcm()
    with _client() as client:
        acc = _auth(staff["accountant"])
        R = stack.urls["recurring"]
        bank = _fund(client, stack, staff["accountant"], "bank")
        rent = _category(client, stack, staff["accountant"], "RENT")
        body = {"name": "Thuê văn phòng", "amount": "35000000", "period": "monthly", "next_due": today.isoformat(),
                "remind_days": 3, "category_id": rent, "department_id": _department_id(stack, "HCNS"), "fund_id": bank["id"]}
        assert client.post(f"{R}/subscriptions", headers=_auth(staff["employee"]), json=body).status_code == 403
        created = client.post(f"{R}/subscriptions", headers=acc, json=body)
        assert created.status_code == 201, created.text
        sid = created.json()["id"]
        assert client.post(f"{R}/reminders/check", headers=acc).json()["created"] >= 1
        assert any("Thuê văn phòng" in n["message"] for n in client.get(f"{R}/notifications", headers=acc).json())
        before = bank["balance_minor"]
        paid = client.post(f"{R}/subscriptions/{sid}/paid", headers=acc, json={})
        assert paid.status_code == 200, paid.text
        assert paid.json()["transaction_id"] and paid.json()["next_due"] > today.isoformat()
        assert _fund(client, stack, staff["accountant"], "bank")["balance_minor"] == before - 35000000


def test_recurring_creates_request_for_approval(stack: _LiveStack, staff) -> None:
    """Khoản định kỳ đến hạn -> hệ thống tự tạo đơn -> trưởng phòng, giám đốc xem kỹ và duyệt -> kế toán chi."""
    today = _today_hcm()
    with _client() as client:
        acc, mgr, director = _auth(staff["accountant"]), _auth(staff["manager"]), _auth(staff["director"])
        R, P = stack.urls["recurring"], stack.urls["planning"]
        rent = _category(client, stack, staff["accountant"], "RENT")
        body = {"name": "Thuê kho KD", "amount": "25000000", "period": "monthly", "next_due": today.isoformat(),
                "remind_days": 3, "category_id": rent, "department_id": _department_id(stack, "KD")}
        sid = client.post(f"{R}/subscriptions", headers=acc, json=body).json()["id"]
        check = client.post(f"{R}/reminders/check", headers=acc).json()
        auto = [r for r in client.get(f"{P}/requests?scope=approve", headers=director).json() if r["auto"] and r["content"].startswith("Thuê kho KD")]
        assert len(auto) == 1 and auto[0]["id"] in check["requests"]
        rid = auto[0]["id"]
        assert auto[0]["requester_role"] == "system" and auto[0]["kind_label"] == "Chi phí định kỳ"
        # Chạy lại không tạo trùng; kỳ tới đã chuyển sang tháng sau.
        client.post(f"{R}/reminders/check", headers=acc)
        sub = next(x for x in client.get(f"{R}/subscriptions", headers=acc).json() if x["id"] == sid)
        assert sub["next_due"] > today.isoformat() and sub["last_request_id"] == rid
        detail = client.get(f"{P}/requests/{rid}", headers=mgr).json()
        assert not detail["can_approve"] and "Thuê kho KD" in detail["auto_reason"] and detail["events"][0]["actor_role"] == "system"
        assert auto[0]["status"] == "pending_director"  # 25 triệu: theo quy tắc giám đốc duyệt
        assert client.post(f"{P}/requests/{rid}/approve", headers=director, json={"password": "Passw0rd123!"}).json()["status"] == "approved"
        cash = _fund(client, stack, staff["accountant"], "bank")
        paid = client.post(f"{P}/requests/{rid}/pay", headers=acc, json={"fund_id": cash["id"], "password": "Passw0rd123!"})
        assert paid.status_code == 200 and paid.json()["status"] == "paid", paid.text
        tx = client.get(f"{stack.urls['ledger']}/transactions/{paid.json()['pay_tx_id']}", headers=acc)
        if tx.status_code == 200:
            assert tx.json()["category_id"] == rent  # phiếu chi dùng đúng khoản mục của chi phí định kỳ


def test_outbox_survives_planning_outage(stack: _LiveStack, staff) -> None:
    """Demo bất đồng bộ: Planning tắt -> sự kiện nằm trong Outbox -> bật lại -> gửi thành công."""
    today = _today_hcm()
    kd = _department_id(stack, "KD")
    with _client() as client:
        acc = _auth(staff["accountant"])
        cash = _fund(client, stack, staff["accountant"], "cash")
        travel = _category(client, stack, staff["accountant"], "TRAVEL")
        stack.stop_service("planning")
        try:
            resp = client.post(f"{stack.urls['ledger']}/transactions", headers=acc, json={
                "fund_id": cash["id"], "category_id": travel, "department_id": kd, "kind": "expense",
                "amount": "100000", "occurred_on": today.isoformat(), "note": "Taxi"})
            assert resp.status_code == 201  # Ledger vẫn ghi sổ dù Planning tắt
            _dispatch(client, stack)
            conn = _mysql_connect(stack.db_cfg, f"{stack.db_prefix}ledger")
            with conn.cursor() as cur:
                cur.execute("SELECT sent,last_error FROM pending_events ORDER BY id DESC LIMIT 1")
                event = cur.fetchone()
            conn.close()
            assert event["sent"] == 0 and event["last_error"]
        finally:
            stack.start_service("planning")
        _dispatch(client, stack)
        conn = _mysql_connect(stack.db_cfg, f"{stack.db_prefix}ledger")
        with conn.cursor() as cur:
            cur.execute("SELECT COUNT(*) AS n FROM pending_events WHERE sent=0")
            assert cur.fetchone()["n"] == 0
        conn.close()


def test_third_party_fx_provider_failure_mapping(stack: _LiveStack) -> None:
    if not stack.managed or stack.mock_fx is None:
        pytest.skip("Third-party mock FX provider mode switching requires managed stack")

    admin_email = f"admin.fx.err.{os.getpid()}@example.test"
    admin_password = "AdminFxErr123!"
    stack.ensure_admin(admin_email, admin_password)

    with _client() as client:
        login = client.post(
            f"{stack.urls['identity']}/auth/login",
            json={"email": admin_email, "password": admin_password},
        )
        assert login.status_code == 200, login.text
        admin_headers = {"Authorization": f"Bearer {login.json()['access_token']}"}

        try:
            for mode, expected_status in (
                ("unauthorized_401", 502),
                ("ratelimit_429", 503),
                ("server_error_500", 502),
            ):
                stack.mock_fx.mode = mode
                resp = client.post(f"{stack.urls['fx']}/rates/sync", headers=admin_headers, json={})
                assert resp.status_code == expected_status, f"mode={mode} got {resp.status_code}: {resp.text}"

            # Stopped third-party provider -> 503 Service Unavailable
            stack.mock_fx.stop()
            stopped_resp = client.post(f"{stack.urls['fx']}/rates/sync", headers=admin_headers, json={})
            assert stopped_resp.status_code == 503, stopped_resp.text

            # Restarted third-party provider -> recovers to 200 OK
            stack.mock_fx.mode = "ok"
            stack.mock_fx.start()
            recovered_resp = client.post(f"{stack.urls['fx']}/rates/sync", headers=admin_headers, json={})
            assert recovered_resp.status_code == 200, recovered_resp.text
            assert recovered_resp.json()["synced_count"] == 12
        finally:
            stack.mock_fx.mode = "ok"
            stack.mock_fx.start()




def test_reports_budget_warning_export_and_usd(stack: _LiveStack, staff) -> None:
    """Thay tính năng cũ: đơn công tác bằng USD (FX), cảnh báo ngân sách sắp vượt, xuất danh sách đơn, so sánh tháng."""
    P = stack.urls["planning"]
    pw = {"password": "Passw0rd123!"}
    hcns = _ensure_staff(stack, f"hcns2.{os.getpid()}@congty.test", "Nhan Vien HCNS Hai", "employee", "HCNS")
    with _client() as client:
        emp, mgr, acc, chief, admin = (_auth(staff[k]) for k in ("employee", "manager", "accountant", "chief", "admin"))
        h = _auth(hcns)
        rate = client.post(f"{stack.urls['fx']}/rates", headers={**admin, "Idempotency-Key": f"usd-{os.getpid()}"},
                           json={"base": "USD", "quote": "VND", "rate": "25000", "effective_on": _today_hcm().isoformat(), "source": "Kiểm thử"})
        assert rate.status_code in (200, 201), rate.text
        usd = client.post(f"{P}/requests", headers=emp, json=_request_body(kind="travel", content="Công tác Singapore hội chợ", amount="100.50", currency="USD"))
        assert usd.status_code == 201, usd.text
        body = usd.json()
        from decimal import Decimal, ROUND_HALF_UP
        expected = (Decimal("100.50") * Decimal(str(body["fx_rate"]))).quantize(Decimal(1), rounding=ROUND_HALF_UP)
        assert int(body["amount_minor"]) == int(expected) and body["fx_currency"] == "USD" and int(body["fx_amount_minor"]) == 10050
        assert client.post(f"{P}/requests", headers=emp, json=_request_body(amount="10", currency="EUR")).status_code == 422
        # Ngân sách mua sắm phòng HCNS: đơn đang chờ cũng được tính, chạm ngưỡng thì cảnh báo, vượt thì báo "sẽ vượt".
        dept = _department_id(stack, "HCNS")
        purchase = _category(client, stack, staff["accountant"], "PURCHASE")
        today = _today_hcm()
        made = client.post(f"{P}/budgets", headers=acc, json={"name": "Mua sắm HCNS kiểm thử", "department_id": dept, "category_id": purchase,
                                                             "limit_amount": "10000000", "start_on": today.isoformat(), "end_on": (today + timedelta(days=30)).isoformat(), "threshold": 80})
        assert made.status_code == 201, made.text
        status = lambda: {b["id"]: b for b in client.get(f"{P}/budgets/status", headers=acc).json()}[made.json()["id"]]
        base = status()  # các bài thử khác có thể đã để lại đơn mua sắm đang chờ của phòng HCNS
        room = 10000000 - base["projected_minor"]
        assert base["level"] == "ok" and room > 2000000
        first = client.post(f"{P}/requests", headers=h, json=_request_body(content="Mua bàn ghế phòng họp", amount=str(room - 1000000)))
        assert first.status_code == 201, first.text
        b = status()
        assert b["level"] == "near" and b["pending_count"] == base["pending_count"] + 1 and b["remaining_minor"] == 1000000
        assert client.post(f"{P}/requests", headers=h, json=_request_body(content="Mua tủ hồ sơ", amount="2000000")).status_code == 201
        b = status()
        assert b["level"] == "over" and b["remaining_minor"] == -1000000
        notes = client.get(f"{stack.urls['recurring']}/notifications", headers=chief).json()
        assert any("VƯỢT" in n["message"] and "Mua sắm HCNS" in n["message"] for n in notes)
        assert client.get(f"{P}/budgets/status", headers=emp).status_code == 403
        # Xuất danh sách đơn: kế toán xem tất cả, trưởng phòng chỉ phòng mình, nhân viên không được.
        exp = client.get(f"{P}/requests/export", params={"department_id": dept}, headers=acc)
        assert exp.status_code == 200 and exp.json()["total"] >= 2
        mine = client.get(f"{P}/requests/export", headers=mgr).json()
        assert all(r["department_id"] == _department_id(stack, "KD") for r in mine["items"])
        paid = client.get(f"{P}/requests/export", params={"status": "paid,settled", "paid_from": "2000-01-01"}, headers=acc).json()
        assert all(r["paid_by"] for r in paid["items"])
        assert client.get(f"{P}/requests/export", headers=emp).status_code == 403
        # Phần cũ đã thay: CSV và gợi ý khoản chi lặp lại không còn.
        q = f"start={today.isoformat()}&end={today.isoformat()}"
        assert client.get(f"{stack.urls['reporting']}/reports.csv?{q}", headers=acc).status_code == 404
        assert client.get(f"{stack.urls['recurring']}/suggestions", headers=acc).status_code == 404


def _totp(secret: str, offset: int = 0) -> str:
    """Mã 6 số theo RFC 6238 (bước 30 giây), như ứng dụng xác thực trên điện thoại."""
    import base64
    import hashlib
    import hmac
    import struct

    key = base64.b32decode(secret + "=" * (-len(secret) % 8), casefold=True)
    digest = hmac.new(key, struct.pack(">Q", int(time.time() // 30) + offset), hashlib.sha1).digest()
    start = digest[-1] & 0x0F
    return f"{(struct.unpack('>I', digest[start:start + 4])[0] & 0x7FFFFFFF) % 1_000_000:06d}"


def _deposit(client, stack, token, amount: str) -> dict:
    bank = _fund(client, stack, token, "bank")
    resp = client.post(f"{stack.urls['ledger']}/transactions", headers=_auth(token), json={
        "fund_id": bank["id"], "category_id": _category(client, stack, token, "REVENUE"), "kind": "income",
        "amount": amount, "occurred_on": _today_hcm().isoformat(), "note": "Nạp quỹ kiểm thử"})
    assert resp.status_code == 201, resp.text
    return bank


def test_line_items_files_payee_reimburse_and_advance_debt(stack: _LiveStack, staff) -> None:
    pid = os.getpid()
    with _client() as client:
        P, I = stack.urls["planning"], stack.urls["identity"]
        emp = _auth(_ensure_staff(stack, f"nhieudong.{pid}@congty.test", "Nhan Vien Nhieu Dong", "employee", "KD"))
        mgr = _auth(staff["manager"])
        acc = _auth(_ensure_staff(stack, f"acc4.{pid}@congty.test", "Ke Toan Bon", "accountant", "KT"))
        bank = _deposit(client, stack, staff["accountant"], "50000000")
        pdf = "data:application/pdf;base64,JVBERi0xLjQ="

        # Tài khoản ngân hàng lưu ở Identity để điền sẵn người nhận tiền.
        account = {"bank_bin": "970436", "account_no": "0011001234567", "account_name": "NGUYEN VAN AN"}
        assert client.put(f"{I}/me/bank-account", headers=emp, json=account).status_code == 200
        assert client.get(f"{I}/me/bank-account", headers=emp).json()["account_no"] == "0011001234567"

        body = {"kind": "travel", "content": "Công tác Hà Nội tháng 12", "password": "Passw0rd123!", "payee": account,
                "items": [{"description": "Vé máy bay", "quantity": 2, "unit_price": "1500000"},
                          {"description": "Khách sạn 2 đêm", "quantity": 2, "unit_price": "900000"}],
                "attachments": [{"name": "ve.png", "data": PNG}, {"name": "hoadon.pdf", "data": pdf}]}
        bad = client.post(f"{P}/requests", headers=emp, json={**body, "amount": "100"})
        assert bad.status_code == 422 and "không khớp" in bad.json()["detail"]
        assert client.post(f"{P}/requests", headers=emp, json={**body, "attachments": [PNG] * 6}).status_code == 422
        created = client.post(f"{P}/requests", headers=emp, json=body)
        assert created.status_code == 201, created.text
        rid = created.json()["id"]
        assert int(created.json()["amount_minor"]) == 4800000 and created.json()["has_attachment"] == 2
        assert created.json()["request_type"] == "advance" and created.json()["payee_account"] == "0011001234567"

        detail = client.get(f"{P}/requests/{rid}", headers=mgr).json()
        assert [int(i["amount_minor"]) for i in detail["items"]] == [3000000, 1800000]
        assert [f["name"] for f in detail["files"]] == ["ve.png", "hoadon.pdf"] and "file" not in detail["files"][0]
        second = client.get(f"{P}/requests/{rid}/files/{detail['files'][1]['id']}", headers=mgr).json()
        assert second["file"] == pdf and second["mime"] == "application/pdf"
        assert client.get(f"{P}/requests/{rid}/attachment", headers=mgr).json()["file"] == PNG  # API cũ vẫn chạy
        assert client.get(f"{P}/requests/{rid}/files/{detail['files'][0]['id']}", headers=_auth(staff["other_manager"])).status_code == 403

        assert client.post(f"{P}/requests/{rid}/approve", headers=mgr, json={"password": "Passw0rd123!"}).json()["status"] == "approved"
        paid = client.post(f"{P}/requests/{rid}/pay", headers=acc, json={"fund_id": bank["id"], "password": "Passw0rd123!"})
        assert paid.status_code == 200 and paid.json()["status"] == "paid", paid.text

        # Công nợ tạm ứng: người gửi thấy khoản của mình, kế toán thấy theo từng người.
        mine = client.get(f"{P}/advances", headers=emp).json()
        assert [x["id"] for x in mine["items"]] == [rid] and mine["total_minor"] == 4800000
        everyone = client.get(f"{P}/advances", headers=acc).json()
        assert any(p["requester_name"] == "Nhan Vien Nhieu Dong" and p["count"] == 1 for p in everyone["by_person"])
        # Đơn tiếp theo của người còn nợ tạm ứng: người duyệt được nhắc.
        nxt = client.post(f"{P}/requests", headers=emp, json=_request_body(content="Mua mực in phòng KD lần hai"))
        warn = next(c for c in client.get(f"{P}/requests/{nxt.json()['id']}", headers=mgr).json()["checks"] if c["label"].startswith("Tạm ứng"))
        assert warn["ok"] is False and f"DN-{rid}" in warn["detail"]

        # Quyết toán theo từng dòng: vé máy bay thực chi 2,7 triệu, khách sạn giữ nguyên.
        assert client.post(f"{P}/requests/{rid}/settle", headers=acc, json={"password": "Passw0rd123!", "actual_amount": "1", "items": []}).status_code == 422
        done = client.post(f"{P}/requests/{rid}/settle", headers=acc, json={"password": "Passw0rd123!", "items": [{"line_no": 1, "actual_amount": "2700000"}]})
        assert done.status_code == 200, done.text
        assert done.json()["status"] == "settled" and int(done.json()["actual_minor"]) == 4500000
        lines = client.get(f"{P}/requests/{rid}", headers=emp).json()["items"]
        assert [int(i["actual_minor"]) for i in lines] == [2700000, 1800000]
        assert client.get(f"{P}/advances", headers=emp).json()["items"] == []

        # Thanh toán hoàn chi: bắt buộc có chứng từ, chi xong là quyết toán luôn.
        reimburse = _request_body(content="Hoàn tiền mua văn phòng phẩm", amount="350000", type="reimburse")
        assert client.post(f"{P}/requests", headers=emp, json=reimburse).status_code == 422
        rb = client.post(f"{P}/requests", headers=emp, json={**reimburse, "attachments": [PNG]}).json()
        assert rb["type_label"] == "Thanh toán hoàn chi"
        client.post(f"{P}/requests/{rb['id']}/approve", headers=mgr, json={"password": "Passw0rd123!"})
        rb_paid = client.post(f"{P}/requests/{rb['id']}/pay", headers=acc, json={"fund_id": bank["id"], "password": "Passw0rd123!"}).json()
        assert rb_paid["status"] == "settled" and int(rb_paid["actual_minor"]) == 350000
        events = [e["action"] for e in client.get(f"{P}/requests/{rb['id']}", headers=emp).json()["events"]]
        assert events == ["submit", "approve", "pay", "settle"]


def test_two_factor_for_large_payments_and_budget_changes(stack: _LiveStack, staff) -> None:
    pid = os.getpid()
    today = _today_hcm()
    with _client() as client:
        P, I = stack.urls["planning"], stack.urls["identity"]
        emp, mgr, director = _auth(staff["employee2"]), _auth(staff["manager"]), _auth(staff["director"])
        acc = _auth(_ensure_staff(stack, f"acc2fa.{pid}@congty.test", "Ke Toan Hai Lop", "accountant", "KT"))
        bank = _deposit(client, stack, staff["accountant"], "200000000")
        assert client.get(f"{P}/policy", headers=emp).json()["otp_min"] == 50000000

        big = client.post(f"{P}/requests", headers=emp, json=_request_body(content="Mua máy chủ cho văn phòng", amount="60000000")).json()
        for approver in (director, _auth(staff["chief"])):
            assert client.post(f"{P}/requests/{big['id']}/approve", headers=approver, json={"password": "Passw0rd123!"}).status_code == 200
        pay = {"fund_id": bank["id"], "password": "Passw0rd123!"}
        not_enrolled = client.post(f"{P}/requests/{big['id']}/pay", headers=acc, json=pay)
        assert not_enrolled.status_code == 403 and "2 lớp" in not_enrolled.json()["detail"]

        # Bật xác thực 2 lớp: cần mật khẩu, rồi nhập đúng mã từ ứng dụng.
        assert client.post(f"{I}/me/totp/setup", headers=acc, json={"password": "sai"}).status_code in (401, 422)
        setup = client.post(f"{I}/me/totp/setup", headers=acc, json={"password": "Passw0rd123!"}).json()
        assert setup["uri"].startswith("otpauth://totp/Finova")
        assert client.post(f"{I}/me/totp/enable", headers=acc, json={"code": "000000" if _totp(setup["secret"]) != "000000" else "111111"}).status_code == 422
        assert client.post(f"{I}/me/totp/enable", headers=acc, json={"code": _totp(setup["secret"])}).json()["totp_enabled"] is True

        assert client.post(f"{P}/requests/{big['id']}/pay", headers=acc, json=pay).status_code == 422
        assert client.post(f"{P}/requests/{big['id']}/pay", headers=acc, json={**pay, "otp": "12"}).status_code == 422
        ok = client.post(f"{P}/requests/{big['id']}/pay", headers=acc, json={**pay, "otp": _totp(setup["secret"], 1)})
        assert ok.status_code == 200 and ok.json()["status"] == "paid", ok.text
        # Khoản nhỏ vẫn chỉ cần mật khẩu.
        small = client.post(f"{P}/requests", headers=emp, json=_request_body(content="Mua giấy in cho phòng", amount="200000")).json()
        client.post(f"{P}/requests/{small['id']}/approve", headers=mgr, json={"password": "Passw0rd123!"})
        assert client.post(f"{P}/requests/{small['id']}/pay", headers=acc, json=pay).status_code == 200

        # Điều chỉnh ngân sách: trưởng phòng đề nghị, giám đốc duyệt, hạn mức đổi theo.
        kd = _department_id(stack, "KD")
        def budget(name, limit, code):
            resp = client.post(f"{P}/budgets", headers=_auth(staff["accountant"]), json={
                "name": name, "department_id": kd, "category_id": _category(client, stack, staff["accountant"], code),
                "limit_amount": limit, "start_on": today.isoformat(), "end_on": (today + timedelta(days=30)).isoformat()})
            assert resp.status_code == 201, resp.text
            return resp.json()["id"]
        target, source = budget(f"Tiếp khách KD {pid}", "10000000", "ENTERTAIN"), budget(f"Khác KD {pid}", "3000000", "OTHER_EXPENSE")
        change = {"kind": "increase", "budget_id": target, "amount": "5000000", "reason": "Hội chợ cuối năm cần tiếp khách", "password": "Passw0rd123!"}
        assert client.post(f"{P}/budget-changes", headers=emp, json=change).status_code == 403
        assert client.post(f"{P}/budget-changes", headers=_auth(staff["other_manager"]), json=change).status_code == 403
        inc = client.post(f"{P}/budget-changes", headers=mgr, json=change)
        assert inc.status_code == 201, inc.text
        assert client.post(f"{P}/budget-changes/{inc.json()['id']}/approve", headers=mgr, json={"password": "Passw0rd123!"}).status_code == 403
        listed = client.get(f"{P}/budget-changes?status=pending", headers=director).json()
        assert any(c["id"] == inc.json()["id"] and c["can_decide"] for c in listed)
        approved = client.post(f"{P}/budget-changes/{inc.json()['id']}/approve", headers=director, json={"password": "Passw0rd123!"})
        assert approved.status_code == 200 and approved.json()["status"] == "approved", approved.text
        assert client.post(f"{P}/budget-changes/{inc.json()['id']}/approve", headers=director, json={"password": "Passw0rd123!"}).status_code == 409
        limits = {b["id"]: int(b["limit_minor"]) for b in client.get(f"{P}/budgets", headers=mgr).json()}
        assert limits[target] == 15000000
        # Chuyển vượt số còn lại của ngân sách nguồn bị chặn khi duyệt; chuyển vừa đủ thì hai bên đổi đúng.
        too_much = client.post(f"{P}/budget-changes", headers=mgr, json={**change, "kind": "transfer", "from_budget_id": source, "amount": "4000000"}).json()
        assert client.post(f"{P}/budget-changes/{too_much['id']}/approve", headers=director, json={"password": "Passw0rd123!"}).status_code == 409
        assert client.post(f"{P}/budget-changes/{too_much['id']}/reject", headers=director, json={"password": "Passw0rd123!"}).status_code == 422
        assert client.post(f"{P}/budget-changes/{too_much['id']}/reject", headers=director, json={"comment": "Vượt số còn lại", "password": "Passw0rd123!"}).json()["status"] == "rejected"
        moved = client.post(f"{P}/budget-changes", headers=mgr, json={**change, "kind": "transfer", "from_budget_id": source, "amount": "3000000"}).json()
        assert client.post(f"{P}/budget-changes/{moved['id']}/approve", headers=director, json={"password": "Passw0rd123!"}).status_code == 200
        limits = {b["id"]: int(b["limit_minor"]) for b in client.get(f"{P}/budgets", headers=mgr).json()}
        assert (limits[target], limits[source]) == (18000000, 0)
        notes = client.get(f"{stack.urls['recurring']}/notifications", headers=mgr).json()
        assert any("điều chỉnh ngân sách" in n["message"] for n in notes)


def test_outbound_notifications_reconciliation_and_forecast(stack: _LiveStack, staff) -> None:
    pid = os.getpid()
    today = _today_hcm().isoformat()
    with _client() as client:
        R, L = stack.urls["recurring"], stack.urls["ledger"]
        who = _ensure_staff(stack, f"telegram.{pid}@congty.test", "Nhan Tin Telegram", "employee", "KD")
        me = client.get(f"{R}/auth/me", headers=_auth(who)).json()

        # Cài kênh nhận: máy chủ có bot Telegram, chưa có SMTP.
        settings_now = client.get(f"{R}/notify-settings", headers=_auth(who)).json()
        assert settings_now["ready"] == {"email": False, "telegram": True} and settings_now["email"] == me["email"]
        assert client.put(f"{R}/notify-settings", headers=_auth(who), json={"email_enabled": True, "email": "khong-hop-le"}).status_code == 422
        assert client.put(f"{R}/notify-settings", headers=_auth(who), json={"email_enabled": False, "telegram_chat_id": "abc"}).status_code == 422
        assert client.put(f"{R}/notify-settings", headers=_auth(who), json={"email_enabled": False, "telegram_chat_id": "987654321"}).json() == {"saved": True}
        assert client.post(f"{R}/notify-settings/test", headers=_auth(who)).json() == {"telegram": "sent"}

        internal = {"X-Service-Key": stack.internal_key}
        note = {"user_id": me["id"], "message": f"DN-999 chờ bạn xử lý {pid}", "dedup_key": f"e2e-tg-{pid}"}
        assert client.post(f"{R}/internal/notifications", headers=internal, json=note).json()["created"] is True
        assert client.post(f"{R}/internal/notifications", headers=internal, json=note).json()["created"] is False
        client.post(f"{R}/internal/reminders/check", headers=internal)
        deadline = time.time() + 5
        while time.time() < deadline and not any(note["message"] in m.get("text", "") for m in stack.telegram.messages):
            time.sleep(0.1)
        sent = [m for m in stack.telegram.messages if note["message"] in m.get("text", "")]
        assert len(sent) == 1 and sent[0]["chat_id"] == "987654321" and sent[0]["path"] == "/bote2e-bot-token/sendMessage"

        # Đối soát sao kê: dòng khớp số tiền, ngày và mã DN tự ghép; nhập lại cùng file không tạo trùng.
        acc = _auth(staff["accountant"])
        bank = _deposit(client, stack, staff["accountant"], f"7{pid % 1000:03d}123")
        tx_amount = int(f"7{pid % 1000:03d}123")
        lines = [{"on": today, "amount": str(tx_amount), "description": "KH chuyen tien hop dong", "ref": "FT001"},
                 {"on": today, "amount": "-15000", "description": "Phi SMS banking", "ref": "FT002"}]
        imported = client.post(f"{L}/statements/import", headers=acc, json={"fund_id": bank["id"], "lines": lines})
        assert imported.status_code == 201, imported.text
        assert imported.json() == {"imported": 2, "duplicates": 0, "matched": 1}
        assert client.post(f"{L}/statements/import", headers=acc, json={"fund_id": bank["id"], "lines": lines}).json()["duplicates"] == 2
        assert client.post(f"{L}/statements/import", headers=_auth(staff["employee"]), json={"fund_id": bank["id"], "lines": lines}).status_code == 403
        view = client.get(f"{L}/statements?fund_id={bank['id']}&start={today}&end={today}", headers=acc).json()
        fee = next(x for x in view["lines"] if x["bank_ref"] == "FT002")
        assert fee["transaction_id"] is None and view["summary"]["unmatched_lines"] >= 1

        # Dự báo dòng tiền: chỉ bộ phận tài chính, 30/60/90 ngày, chia theo tuần.
        rep = stack.urls["reporting"]
        assert client.get(f"{rep}/forecast?days=30", headers=_auth(staff["employee"])).status_code == 403
        assert client.get(f"{rep}/forecast?days=45", headers=acc).status_code == 422
        fc = client.get(f"{rep}/forecast?days=60&income=0", headers=acc)
        assert fc.status_code == 200, fc.text
        data = fc.json()
        assert data["days"] == 60 and len(data["buckets"]) == 9 and data["sources_failed"] == []
        assert data["closing_minor"] == data["opening_minor"] - data["outflow_minor"]
