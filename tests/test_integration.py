"""Automated Unit 22 live multi-service E2E and failure-scenario test suite."""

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
            db_prefix=os.getenv("DB_PREFIX", "kthdv_"),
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

    tmp_dir = tempfile.TemporaryDirectory(prefix="kthdv_e2e_")
    tmp_path = Path(tmp_dir.name)
    mysqld_proc: subprocess.Popen | None = None
    mock_fx: _MockFxProvider | None = None
    live_stack: _LiveStack | None = None

    try:
        mysqld_proc = _start_mysqld_if_needed(db_cfg, tmp_path)

        priv_pem, pub_pem = _generate_rsa_pair()
        priv_path = tmp_path / "jwt_private.pem"
        pub_path = tmp_path / "jwt_public.pem"
        priv_path.write_text(priv_pem, encoding="utf-8")
        pub_path.write_text(pub_pem, encoding="utf-8")

        mock_fx = _MockFxProvider(effective_on=_today_hcm().isoformat())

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

        yield live_stack
    finally:
        if live_stack is not None:
            for name in reversed(NAMES):
                live_stack.stop_service(name)
        if mock_fx is not None:
            mock_fx.stop()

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
        tmp_dir.cleanup()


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


def test_rs256_jwt_auth_decentralized_verification_and_rbac(stack: _LiveStack) -> None:
    email = f"rbac.user.{os.getpid()}@example.test"
    password = "RbacUser123!"
    with _client() as client:
        reg = client.post(
            f"{stack.urls['identity']}/users",
            json={"email": email, "name": "RBAC User", "password": password},
        )
        assert reg.status_code == 201, reg.text
        created_user = reg.json()
        assert created_user["role"] == "user"

        token_resp = client.post(
            f"{stack.urls['identity']}/token",
            data={"username": email, "password": password},
        )
        assert token_resp.status_code == 200, token_resp.text
        form_token = token_resp.json()["access_token"]

        login_resp = client.post(
            f"{stack.urls['identity']}/auth/login",
            json={"email": email, "password": password},
        )
        assert login_resp.status_code == 200, login_resp.text
        json_token = login_resp.json()["access_token"]

        pubkey_resp = client.get(f"{stack.urls['identity']}/auth/public-key")
        assert pubkey_resp.status_code == 200, pubkey_resp.text
        pubkey_data = pubkey_resp.json()
        assert pubkey_data["algorithm"] == "RS256"
        public_key = pubkey_data["public_key"]

        for tok in (form_token, json_token):
            header = jwt.get_unverified_header(tok)
            assert header["alg"] == "RS256"
            claims = jwt.decode(tok, public_key, algorithms=["RS256"])
            assert claims["sub"] == str(created_user["id"])
            assert claims["email"] == email
            assert claims["role"] == "user"

        tampered = json_token[:-4] + ("AAAA" if json_token[-4:] != "AAAA" else "BBBB")
        expired_token = ""
        if stack.private_key_pem:
            expired_token = jwt.encode(
                {
                    "sub": str(created_user["id"]),
                    "uid": created_user["id"],
                    "email": email,
                    "name": "RBAC User",
                    "role": "user",
                    "jti": secrets.token_hex(16),
                    "iat": int(time.time()) - 3600,
                    "exp": int(time.time()) - 60,
                },
                stack.private_key_pem,
                algorithm="RS256",
            )

        protected_probes = [
            ("identity", "/auth/me"),
            ("ledger", "/wallets"),
            ("planning", "/budgets"),
            ("recurring", "/notifications"),
            ("fx", "/rates"),
            ("reporting", "/reports?start=2026-10-01&end=2026-10-31"),
        ]
        bad_tokens = ["not.a.jwt", tampered] + ([expired_token] if expired_token else [])
        for service_name, path in protected_probes:
            missing = client.get(f"{stack.urls[service_name]}{path}")
            assert missing.status_code == 401, f"{service_name} missing token -> {missing.status_code}"
            for bad in bad_tokens:
                resp = client.get(
                    f"{stack.urls[service_name]}{path}",
                    headers={"Authorization": f"Bearer {bad}"},
                )
                assert resp.status_code == 401, f"{service_name} bad token -> {resp.status_code}: {resp.text}"

        # Regular user RBAC checks (403)
        user_headers = {"Authorization": f"Bearer {json_token}"}
        fx_forbidden = client.post(
            f"{stack.urls['fx']}/rates",
            headers=user_headers,
            json={
                "base": "USD",
                "quote": "VND",
                "rate": "25000",
                "effective_on": _today_hcm().isoformat(),
                "source": "Unauthorized User",
            },
        )
        assert fx_forbidden.status_code == 403, fx_forbidden.text

        for service_name in NAMES:
            admin_resp = client.get(f"{stack.urls[service_name]}/admin/data", headers=user_headers)
            assert admin_resp.status_code == 403, f"{service_name} /admin/data -> {admin_resp.status_code}"

        # Logout revokes session on identity
        me_ok = client.get(f"{stack.urls['identity']}/auth/me", headers=user_headers)
        assert me_ok.status_code == 200, me_ok.text

        logout_resp = client.post(f"{stack.urls['identity']}/auth/logout", headers=user_headers)
        assert logout_resp.status_code == 200, logout_resp.text

        me_revoked = client.get(f"{stack.urls['identity']}/auth/me", headers=user_headers)
        assert me_revoked.status_code == 401, me_revoked.text


def test_complete_e2e_business_workflow(stack: _LiveStack) -> None:
    today_d = _today_hcm()
    today_str = today_d.isoformat()
    month_start = today_d.replace(day=1).isoformat()
    next_month_first = (today_d.replace(day=28) + timedelta(days=4)).replace(day=1)
    month_end = (next_month_first - timedelta(days=1)).isoformat()
    prev_end_d = today_d.replace(day=1) - timedelta(days=1)
    prev_start = prev_end_d.replace(day=1).isoformat()
    prev_end = prev_end_d.isoformat()

    admin_email = os.getenv("E2E_ADMIN_EMAIL", f"admin.e2e.{os.getpid()}@example.test")
    admin_password = os.getenv("E2E_ADMIN_PASSWORD", "AdminE2E123!")
    if stack.managed:
        stack.ensure_admin(admin_email, admin_password)

    with _client() as client:
        admin_login = client.post(
            f"{stack.urls['identity']}/auth/login",
            json={"email": admin_email, "password": admin_password},
        )
        assert admin_login.status_code == 200, admin_login.text
        admin_headers = {"Authorization": f"Bearer {admin_login.json()['access_token']}"}

        _, user_token = _register_and_login(
            client,
            stack,
            f"flow.user.{os.getpid()}@example.test",
            "Workflow User",
        )
        user_headers = {"Authorization": f"Bearer {user_token}"}

        # 1. Create wallet & categories on ledger
        wallet_resp = client.post(
            f"{stack.urls['ledger']}/wallets",
            headers=user_headers,
            json={"name": "Ví chính E2E", "currency": "VND"},
        )
        assert wallet_resp.status_code == 201, wallet_resp.text
        wallet_id = wallet_resp.json()["id"]

        inc_cat_resp = client.post(
            f"{stack.urls['ledger']}/categories",
            headers=user_headers,
            json={"name": "Lương E2E", "kind": "income"},
        )
        assert inc_cat_resp.status_code == 201, inc_cat_resp.text
        inc_cat_id = inc_cat_resp.json()["id"]

        exp_cat_resp = client.post(
            f"{stack.urls['ledger']}/categories",
            headers=user_headers,
            json={"name": "Ăn uống E2E", "kind": "expense"},
        )
        assert exp_cat_resp.status_code == 201, exp_cat_resp.text
        exp_cat_id = exp_cat_resp.json()["id"]

        # 2. Create budget on planning
        budget_resp = client.post(
            f"{stack.urls['planning']}/budgets",
            headers=user_headers,
            json={
                "name": "Ngân sách ăn uống E2E",
                "category_id": exp_cat_id,
                "currency": "VND",
                "limit_amount": "1000000",
                "start_on": month_start,
                "end_on": month_end,
                "threshold": 80,
            },
        )
        assert budget_resp.status_code == 201, budget_resp.text
        budget_id = budget_resp.json()["id"]

        # 3. Record previous month income (for /compare), current income & expense with Idempotency-Key
        prev_inc_resp = client.post(
            f"{stack.urls['ledger']}/transactions",
            headers={**user_headers, "Idempotency-Key": "e2e-prev-inc-1"},
            json={
                "wallet_id": wallet_id,
                "category_id": inc_cat_id,
                "kind": "income",
                "amount": "2000000",
                "occurred_on": prev_end,
                "note": "Thu nhập tháng trước",
            },
        )
        assert prev_inc_resp.status_code == 201, prev_inc_resp.text

        inc_resp = client.post(
            f"{stack.urls['ledger']}/transactions",
            headers={**user_headers, "Idempotency-Key": "e2e-curr-inc-1"},
            json={
                "wallet_id": wallet_id,
                "category_id": inc_cat_id,
                "kind": "income",
                "amount": "5000000",
                "occurred_on": today_str,
                "note": "Lương tháng hiện tại",
            },
        )
        assert inc_resp.status_code == 201, inc_resp.text

        exp_payload = {
            "wallet_id": wallet_id,
            "category_id": exp_cat_id,
            "kind": "expense",
            "amount": "850000",
            "occurred_on": today_str,
            "note": "Chi ăn uống E2E",
        }
        exp_resp = client.post(
            f"{stack.urls['ledger']}/transactions",
            headers={**user_headers, "Idempotency-Key": "e2e-curr-exp-1"},
            json=exp_payload,
        )
        assert exp_resp.status_code == 201, exp_resp.text
        exp_tx_id = exp_resp.json()["id"]

        # Idempotent replay returns same transaction without duplicating balance entry
        exp_replay = client.post(
            f"{stack.urls['ledger']}/transactions",
            headers={**user_headers, "Idempotency-Key": "e2e-curr-exp-1"},
            json=exp_payload,
        )
        assert exp_replay.status_code == 201, exp_replay.text
        assert exp_replay.json()["id"] == exp_tx_id

        # Same Idempotency-Key with mismatched payload -> 409
        exp_conflict = client.post(
            f"{stack.urls['ledger']}/transactions",
            headers={**user_headers, "Idempotency-Key": "e2e-curr-exp-1"},
            json={**exp_payload, "amount": "900000"},
        )
        assert exp_conflict.status_code == 409, exp_conflict.text

        # 4. Dispatch outbox -> planning evaluates budget -> recurring stores alert
        dispatch_resp = client.post(
            f"{stack.urls['ledger']}/internal/dispatch",
            headers={"X-Service-Key": stack.internal_key},
        )
        assert dispatch_resp.status_code == 200, dispatch_resp.text
        assert dispatch_resp.json()["processed"] >= 3

        budgets_resp = client.get(f"{stack.urls['planning']}/budgets", headers=user_headers)
        assert budgets_resp.status_code == 200, budgets_resp.text
        matched_budget = next(b for b in budgets_resp.json() if b["id"] == budget_id)
        assert int(matched_budget["spent_minor"]) == 850000
        assert float(matched_budget["used_percent"]) == 85.0

        notifs_resp = client.get(f"{stack.urls['recurring']}/notifications", headers=user_headers)
        assert notifs_resp.status_code == 200, notifs_resp.text
        assert any(n["dedup_key"] == f"budget:{budget_id}:80" for n in notifs_resp.json())

        # 5. Recurring subscription, reminders check, and mark paid
        sub_resp = client.post(
            f"{stack.urls['recurring']}/subscriptions",
            headers=user_headers,
            json={
                "name": "Internet E2E",
                "amount": "200000",
                "currency": "VND",
                "period": "monthly",
                "next_due": today_str,
                "remind_days": 3,
            },
        )
        assert sub_resp.status_code == 201, sub_resp.text
        sub_id = sub_resp.json()["id"]

        rem_resp = client.post(f"{stack.urls['recurring']}/reminders/check", headers=user_headers)
        assert rem_resp.status_code == 200, rem_resp.text
        assert rem_resp.json()["created"] >= 1

        notifs_after = client.get(f"{stack.urls['recurring']}/notifications", headers=user_headers)
        assert notifs_after.status_code == 200
        assert any(n["dedup_key"] == f"subscription:{sub_id}:{today_str}" for n in notifs_after.json())

        paid_resp = client.post(
            f"{stack.urls['recurring']}/subscriptions/{sub_id}/paid",
            headers=user_headers,
        )
        assert paid_resp.status_code == 200, paid_resp.text
        assert paid_resp.json()["next_due"] > today_str

        # 6. FX sync (with Idempotency-Key), webhook (plus duplicate event_id), and convert
        if stack.mock_fx is not None:
            stack.mock_fx.mode = "ok"
            stack.mock_fx.effective_on = today_str

        sync_resp = client.post(
            f"{stack.urls['fx']}/rates/sync",
            headers={**admin_headers, "Idempotency-Key": "e2e-fx-sync-1"},
            json={"source": "mock-fx-provider"},
        )
        assert sync_resp.status_code == 200, sync_resp.text
        sync_data = sync_resp.json()
        assert sync_data["synced_count"] == 12
        assert len(sync_data["rates"]) == 12
        if stack.mock_fx is not None:
            assert "e2e-fx-provider-key" in stack.mock_fx.seen_api_keys

        sync_replay = client.post(
            f"{stack.urls['fx']}/rates/sync",
            headers={**admin_headers, "Idempotency-Key": "e2e-fx-sync-1"},
            json={"source": "mock-fx-provider"},
        )
        assert sync_replay.status_code == 200
        assert sync_replay.json() == sync_data

        sync_conflict = client.post(
            f"{stack.urls['fx']}/rates/sync",
            headers={**admin_headers, "Idempotency-Key": "e2e-fx-sync-1"},
            json={"source": "different-source"},
        )
        assert sync_conflict.status_code == 409, sync_conflict.text

        webhook_payload = {
            "event_id": f"evt_e2e_{os.getpid()}",
            "base": "USD",
            "quote": "VND",
            "rate": "25500",
            "effective_on": today_str,
            "source": "E2E Webhook",
        }
        wh_first = client.post(
            f"{stack.urls['fx']}/webhooks/fx-rates",
            headers={"X-Webhook-Secret": stack.webhook_secret},
            json=webhook_payload,
        )
        assert wh_first.status_code == 200, wh_first.text
        assert wh_first.json() == {"received": True, "duplicate": False, "event_id": webhook_payload["event_id"]}

        wh_dup = client.post(
            f"{stack.urls['fx']}/webhooks/fx-rates",
            headers={"X-Webhook-Secret": stack.webhook_secret},
            json=webhook_payload,
        )
        assert wh_dup.status_code == 200, wh_dup.text
        assert wh_dup.json() == {"received": True, "duplicate": True, "event_id": webhook_payload["event_id"]}

        conv_resp = client.post(
            f"{stack.urls['fx']}/convert",
            headers=user_headers,
            json={"base": "USD", "quote": "VND", "amount": "10", "as_of": today_str},
        )
        assert conv_resp.status_code == 200, conv_resp.text
        assert conv_resp.json()["converted_amount"] == "255000"

        # 7. Reporting endpoints (requests, dashboard, reports, compare, reports.csv)
        req_resp = client.post(
            f"{stack.urls['reporting']}/reports/requests",
            headers=user_headers,
            json={"start": month_start, "end": month_end},
        )
        assert req_resp.status_code == 201, req_resp.text

        dash_resp = client.get(
            f"{stack.urls['reporting']}/dashboard?start={month_start}&end={month_end}",
            headers=user_headers,
        )
        assert dash_resp.status_code == 200, dash_resp.text
        dash = dash_resp.json()
        assert dash["by_currency"]["VND"]["income_minor"] == 5000000
        assert dash["by_currency"]["VND"]["expense_minor"] == 850000
        assert dash["by_currency"]["VND"]["net_minor"] == 4150000
        assert dash["wallet_total_minor_by_currency"]["VND"] == 6150000

        rep_resp = client.get(
            f"{stack.urls['reporting']}/reports?start={month_start}&end={month_end}",
            headers=user_headers,
        )
        assert rep_resp.status_code == 200, rep_resp.text
        assert rep_resp.json()["record_count"] == 2

        cmp_resp = client.get(
            f"{stack.urls['reporting']}/compare?start={month_start}&end={month_end}"
            f"&previous_start={prev_start}&previous_end={prev_end}",
            headers=user_headers,
        )
        assert cmp_resp.status_code == 200, cmp_resp.text
        cmp_data = cmp_resp.json()
        assert cmp_data["previous"]["by_currency"]["VND"]["income_minor"] == 2000000
        assert cmp_data["difference_minor"]["VND"]["income_minor"] == 3000000
        assert cmp_data["difference_minor"]["VND"]["net_minor"] == 2150000

        csv_resp = client.get(
            f"{stack.urls['reporting']}/reports.csv?start={month_start}&end={month_end}",
            headers=user_headers,
        )
        assert csv_resp.status_code == 200, csv_resp.text
        assert "text/csv" in csv_resp.headers.get("content-type", "")
        assert "VND,5000000,850000,4150000" in csv_resp.text

        # 8. Adjust and reverse transactions update balances cleanly
        adj_resp = client.post(
            f"{stack.urls['ledger']}/transactions/{exp_tx_id}/adjust",
            headers=user_headers,
            json={
                "wallet_id": wallet_id,
                "category_id": exp_cat_id,
                "kind": "expense",
                "amount": "600000",
                "occurred_on": today_str,
                "note": "Điều chỉnh chi tiêu",
            },
        )
        assert adj_resp.status_code == 200, adj_resp.text
        replacement_id = adj_resp.json()["replacement"]["id"]

        wallets_after_adj = client.get(f"{stack.urls['ledger']}/wallets", headers=user_headers)
        assert wallets_after_adj.status_code == 200
        assert next(w for w in wallets_after_adj.json() if w["id"] == wallet_id)["balance_minor"] == 6400000

        rev_resp = client.post(
            f"{stack.urls['ledger']}/transactions/{replacement_id}/reverse",
            headers=user_headers,
        )
        assert rev_resp.status_code == 200, rev_resp.text

        wallets_after_rev = client.get(f"{stack.urls['ledger']}/wallets", headers=user_headers)
        assert wallets_after_rev.status_code == 200
        assert next(w for w in wallets_after_rev.json() if w["id"] == wallet_id)["balance_minor"] == 7000000

        rep_after_rev = client.get(
            f"{stack.urls['reporting']}/reports?start={month_start}&end={month_end}",
            headers=user_headers,
        )
        assert rep_after_rev.status_code == 200
        assert rep_after_rev.json()["by_currency"]["VND"]["expense_minor"] == 0
        assert rep_after_rev.json()["record_count"] == 1


def test_validation_and_domain_failure_scenarios(stack: _LiveStack) -> None:
    today_str = _today_hcm().isoformat()
    with _client() as client:
        _, token = _register_and_login(
            client,
            stack,
            f"validation.user.{os.getpid()}@example.test",
            "Validation User",
        )
        headers = {"Authorization": f"Bearer {token}"}

        # 422 bad email
        bad_email = client.post(
            f"{stack.urls['identity']}/users",
            json={"email": "not-an-email", "name": "Bad Email", "password": "Password123!"},
        )
        assert bad_email.status_code == 422, bad_email.text

        # 422 non-VND wallet
        bad_wallet = client.post(
            f"{stack.urls['ledger']}/wallets",
            headers=headers,
            json={"name": "USD Wallet", "currency": "USD"},
        )
        assert bad_wallet.status_code == 422, bad_wallet.text

        # Setup valid wallet + category for negative amount test
        wallet_id = client.post(
            f"{stack.urls['ledger']}/wallets",
            headers=headers,
            json={"name": "Ví hợp lệ", "currency": "VND"},
        ).json()["id"]
        cat_id = client.post(
            f"{stack.urls['ledger']}/categories",
            headers=headers,
            json={"name": "Chi tiêu hợp lệ", "kind": "expense"},
        ).json()["id"]

        # 422 negative amount
        neg_tx = client.post(
            f"{stack.urls['ledger']}/transactions",
            headers=headers,
            json={
                "wallet_id": wallet_id,
                "category_id": cat_id,
                "kind": "expense",
                "amount": "-5000",
                "occurred_on": today_str,
                "note": "Negative amount",
            },
        )
        assert neg_tx.status_code == 422, neg_tx.text

        # 422/404 invalid category_id in planning
        bad_budget = client.post(
            f"{stack.urls['planning']}/budgets",
            headers=headers,
            json={
                "name": "Bad Category Budget",
                "category_id": 999999,
                "currency": "VND",
                "limit_amount": "500000",
                "start_on": today_str,
                "end_on": today_str,
                "threshold": 80,
            },
        )
        assert bad_budget.status_code in (404, 422), bad_budget.text

        # 404 missing FX rate in /convert
        missing_rate = client.post(
            f"{stack.urls['fx']}/convert",
            headers=headers,
            json={"base": "EUR", "quote": "JPY", "amount": "10", "as_of": "1990-01-01"},
        )
        assert missing_rate.status_code == 404, missing_rate.text

        # 401 invalid / missing webhook secret on /webhooks/fx-rates
        wh_payload = {
            "event_id": "evt_invalid_secret",
            "base": "USD",
            "quote": "VND",
            "rate": "25000",
            "effective_on": today_str,
        }
        wh_missing = client.post(f"{stack.urls['fx']}/webhooks/fx-rates", json=wh_payload)
        assert wh_missing.status_code == 401, wh_missing.text

        wh_wrong = client.post(
            f"{stack.urls['fx']}/webhooks/fx-rates",
            headers={"X-Webhook-Secret": "totally-wrong-secret"},
            json=wh_payload,
        )
        assert wh_wrong.status_code == 401, wh_wrong.text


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


def test_partial_failure_and_downstream_outage_recovery(stack: _LiveStack) -> None:
    if not stack.managed:
        pytest.skip("Downstream process stop/restart scenario requires managed stack")

    today_d = _today_hcm()
    today_str = today_d.isoformat()
    month_start = today_d.replace(day=1).isoformat()
    next_month_first = (today_d.replace(day=28) + timedelta(days=4)).replace(day=1)
    month_end = (next_month_first - timedelta(days=1)).isoformat()

    admin_email = f"admin.outage.{os.getpid()}@example.test"
    admin_password = "AdminOutage123!"
    stack.ensure_admin(admin_email, admin_password)

    with _client() as client:
        admin_login = client.post(
            f"{stack.urls['identity']}/auth/login",
            json={"email": admin_email, "password": admin_password},
        )
        assert admin_login.status_code == 200, admin_login.text
        admin_headers = {"Authorization": f"Bearer {admin_login.json()['access_token']}"}

        # Seed a known FX rate so decentralized RS256 /convert works independently of identity
        seed_rate = client.post(
            f"{stack.urls['fx']}/rates",
            headers=admin_headers,
            json={
                "base": "EUR",
                "quote": "VND",
                "rate": "27000",
                "effective_on": today_str,
                "source": "Outage Seed",
            },
        )
        assert seed_rate.status_code in (200, 201), seed_rate.text

        user_info, user_token = _register_and_login(
            client,
            stack,
            f"outage.user.{os.getpid()}@example.test",
            "Outage User",
        )
        user_id = user_info["id"]
        user_headers = {"Authorization": f"Bearer {user_token}"}

        wallet_id = client.post(
            f"{stack.urls['ledger']}/wallets",
            headers=user_headers,
            json={"name": "Ví chịu lỗi", "currency": "VND"},
        ).json()["id"]
        exp_cat_id = client.post(
            f"{stack.urls['ledger']}/categories",
            headers=user_headers,
            json={"name": "Chi chịu lỗi", "kind": "expense"},
        ).json()["id"]
        budget_id = client.post(
            f"{stack.urls['planning']}/budgets",
            headers=user_headers,
            json={
                "name": "Ngân sách phục hồi",
                "category_id": exp_cat_id,
                "currency": "VND",
                "limit_amount": "100000",
                "start_on": month_start,
                "end_on": month_end,
                "threshold": 50,
            },
        ).json()["id"]

        # Drain any prior pending_events before outage test
        drain = client.post(
            f"{stack.urls['ledger']}/internal/dispatch",
            headers={"X-Service-Key": stack.internal_key},
        )
        assert drain.status_code == 200

        # Part A: Stop planning -> ledger transaction succeeds, dispatch records last_error & sent=0 -> recover
        try:
            stack.stop_service("planning")

            tx_during_outage = client.post(
                f"{stack.urls['ledger']}/transactions",
                headers=user_headers,
                json={
                    "wallet_id": wallet_id,
                    "category_id": exp_cat_id,
                    "kind": "expense",
                    "amount": "60000",
                    "occurred_on": today_str,
                    "note": "Giao dịch khi Planning ngừng",
                },
            )
            assert tx_during_outage.status_code == 201, tx_during_outage.text

            with pytest.raises(httpx.HTTPError):
                client.get(f"{stack.urls['planning']}/budgets", headers=user_headers)

            failed_dispatch = client.post(
                f"{stack.urls['ledger']}/internal/dispatch",
                headers={"X-Service-Key": stack.internal_key},
            )
            assert failed_dispatch.status_code == 200, failed_dispatch.text
            assert failed_dispatch.json()["processed"] >= 1

            conn = _mysql_connect(stack.db_cfg, f"{stack.db_prefix}ledger")
            try:
                with conn.cursor() as cur:
                    cur.execute(
                        "SELECT id, sent, attempts, next_try_at, NOW() AS db_now, last_error "
                        "FROM pending_events WHERE user_id=%s ORDER BY id DESC LIMIT 1",
                        (user_id,),
                    )
                    pending_row = cur.fetchone()
            finally:
                conn.close()
            assert pending_row is not None
            assert pending_row["sent"] == 0
            assert pending_row["attempts"] == 1
            assert pending_row["next_try_at"] > pending_row["db_now"]
            assert pending_row["last_error"] != ""

            # Restart planning; event is still in backoff window so immediate dispatch skips it
            stack.start_service("planning")
            during_backoff = client.post(
                f"{stack.urls['ledger']}/internal/dispatch",
                headers={"X-Service-Key": stack.internal_key},
            )
            assert during_backoff.status_code == 200, during_backoff.text
            assert during_backoff.json()["processed"] == 0

            # Admin retry resets attempts=0 and next_try_at=NOW() so recovery dispatch succeeds
            retry_resp = client.post(
                f"{stack.urls['ledger']}/admin/pending-events/{pending_row['id']}/retry",
                headers=admin_headers,
            )
            assert retry_resp.status_code == 200, retry_resp.text
            assert retry_resp.json() == {"id": pending_row["id"], "attempts": 0, "retried": True}

            recovered_dispatch = client.post(
                f"{stack.urls['ledger']}/internal/dispatch",
                headers={"X-Service-Key": stack.internal_key},
            )
            assert recovered_dispatch.status_code == 200, recovered_dispatch.text
            assert recovered_dispatch.json()["processed"] >= 1

            conn = _mysql_connect(stack.db_cfg, f"{stack.db_prefix}ledger")
            try:
                with conn.cursor() as cur:
                    cur.execute("SELECT sent, attempts, last_error FROM pending_events WHERE id=%s", (pending_row["id"],))
                    replayed_row = cur.fetchone()
            finally:
                conn.close()
            assert replayed_row["sent"] == 1
            assert replayed_row["attempts"] == 0
            assert replayed_row["last_error"] == ""

            notifs = client.get(f"{stack.urls['recurring']}/notifications", headers=user_headers)
            assert notifs.status_code == 200, notifs.text
            assert any(n["dedup_key"] == f"budget:{budget_id}:50" for n in notifs.json())
        finally:
            stack.start_service("planning")

        # Part B: Stop ledger -> reporting returns 503; stop identity -> RS256 still works on fx -> recover
        try:
            stack.stop_service("ledger")
            rep_down = client.get(
                f"{stack.urls['reporting']}/reports?start={month_start}&end={month_end}",
                headers=user_headers,
            )
            assert rep_down.status_code == 503, rep_down.text

            stack.stop_service("identity")
            fx_rates = client.get(f"{stack.urls['fx']}/rates", headers=user_headers)
            assert fx_rates.status_code == 200, fx_rates.text

            fx_convert = client.post(
                f"{stack.urls['fx']}/convert",
                headers=user_headers,
                json={"base": "EUR", "quote": "VND", "amount": "2", "as_of": today_str},
            )
            assert fx_convert.status_code == 200, fx_convert.text
            assert fx_convert.json()["converted_amount"] == "54000"
        finally:
            stack.start_service("identity")
            stack.start_service("ledger")

        rep_recovered = client.get(
            f"{stack.urls['reporting']}/reports?start={month_start}&end={month_end}",
            headers=user_headers,
        )
        assert rep_recovered.status_code == 200, rep_recovered.text
        assert rep_recovered.json()["by_currency"]["VND"]["expense_minor"] == 60000

        me_recovered = client.get(f"{stack.urls['identity']}/auth/me", headers=user_headers)
        assert me_recovered.status_code == 200, me_recovered.text


def test_concurrent_idempotency_outbox_non_blocking_and_sse_stream(stack: _LiveStack) -> None:
    if not stack.managed:
        pytest.skip("Requires managed stack with direct MySQL inspection")

    today_d = _today_hcm()
    today_str = today_d.isoformat()
    month_start = today_d.replace(day=1).isoformat()
    next_month_first = (today_d.replace(day=28) + timedelta(days=4)).replace(day=1)
    month_end = (next_month_first - timedelta(days=1)).isoformat()

    with _client() as client:
        user_info, token = _register_and_login(
            client,
            stack,
            f"race.sse.{os.getpid()}@example.test",
            "Race SSE User",
        )
        user_id = user_info["id"]
        headers = {"Authorization": f"Bearer {token}"}

        wallet_id = client.post(
            f"{stack.urls['ledger']}/wallets",
            headers=headers,
            json={"name": "Ví đồng thời", "currency": "VND"},
        ).json()["id"]
        cat_id = client.post(
            f"{stack.urls['ledger']}/categories",
            headers=headers,
            json={"name": "Chi đồng thời", "kind": "expense"},
        ).json()["id"]

        # 1. Two concurrent threads sending the exact same Idempotency-Key -> same tx id, 1 DB row
        same_key = f"concurrent-same-{os.getpid()}"
        payload = {
            "wallet_id": wallet_id,
            "category_id": cat_id,
            "kind": "expense",
            "amount": "75000",
            "occurred_on": today_str,
            "note": "Concurrent identical tx",
        }
        barrier = threading.Barrier(2)
        responses: list[httpx.Response] = []
        errors: list[BaseException] = []

        def send_tx(body: dict[str, Any], key: str) -> None:
            try:
                with _client() as thread_client:
                    barrier.wait(timeout=5)
                    resp = thread_client.post(
                        f"{stack.urls['ledger']}/transactions",
                        headers={**headers, "Idempotency-Key": key},
                        json=body,
                    )
                    responses.append(resp)
            except BaseException as exc:
                errors.append(exc)

        t1 = threading.Thread(target=send_tx, args=(payload, same_key))
        t2 = threading.Thread(target=send_tx, args=(payload, same_key))
        t1.start()
        t2.start()
        t1.join(timeout=15)
        t2.join(timeout=15)

        assert not errors, errors
        assert len(responses) == 2
        assert all(r.status_code == 201 for r in responses), [r.text for r in responses]
        assert responses[0].json()["id"] == responses[1].json()["id"]

        conn = _mysql_connect(stack.db_cfg, f"{stack.db_prefix}ledger")
        try:
            with conn.cursor() as cur:
                cur.execute(
                    "SELECT COUNT(*) AS cnt FROM transactions WHERE user_id=%s AND request_key=%s",
                    (user_id, same_key),
                )
                assert cur.fetchone()["cnt"] == 1
        finally:
            conn.close()

        # 2. Thirty failed/exhausted pending_events do not block the 31st event
        conn = _mysql_connect(stack.db_cfg, f"{stack.db_prefix}ledger")
        try:
            with conn.cursor() as cur:
                cur.execute("UPDATE pending_events SET sent=1 WHERE sent=0")
                cur.executemany(
                    "INSERT INTO pending_events(user_id, sent, attempts, next_try_at, last_error) "
                    "VALUES(%s, 0, 5, NOW() - INTERVAL 1 MINUTE, 'exhausted')",
                    [(999000 + i,) for i in range(30)],
                )
                cur.execute("INSERT INTO pending_events(user_id) VALUES(%s)", (user_id,))
                event_31_id = cur.lastrowid
            conn.commit()
        finally:
            conn.close()

        dispatch_resp = client.post(
            f"{stack.urls['ledger']}/internal/dispatch",
            headers={"X-Service-Key": stack.internal_key},
        )
        assert dispatch_resp.status_code == 200, dispatch_resp.text
        assert dispatch_resp.json()["processed"] == 1

        conn = _mysql_connect(stack.db_cfg, f"{stack.db_prefix}ledger")
        try:
            with conn.cursor() as cur:
                cur.execute("SELECT sent FROM pending_events WHERE id=%s", (event_31_id,))
                assert cur.fetchone()["sent"] == 1
        finally:
            conn.close()

        # 3. Realtime SSE stream receives budget notification when over-budget transaction dispatches
        budget_resp = client.post(
            f"{stack.urls['planning']}/budgets",
            headers=headers,
            json={
                "name": "Ngân sách SSE",
                "category_id": cat_id,
                "currency": "VND",
                "limit_amount": "100000",
                "start_on": month_start,
                "end_on": month_end,
                "threshold": 80,
            },
        )
        assert budget_resp.status_code == 201, budget_resp.text

        connected = threading.Event()
        sse_events: list[dict[str, Any]] = []
        sse_errors: list[BaseException] = []

        def listen_sse() -> None:
            try:
                with httpx.Client(timeout=httpx.Timeout(10.0, read=10.0), trust_env=False) as sse_client:
                    with sse_client.stream(
                        "GET",
                        f"{stack.urls['recurring']}/notifications/stream",
                        headers=headers,
                    ) as resp:
                        assert resp.status_code == 200
                        assert "text/event-stream" in resp.headers.get("content-type", "")
                        for line in resp.iter_lines():
                            if line.startswith(": connected"):
                                connected.set()
                            elif line.startswith("data: "):
                                sse_events.append(json.loads(line[6:]))
                                break
            except BaseException as exc:
                sse_errors.append(exc)
                connected.set()

        listener = threading.Thread(target=listen_sse, daemon=True)
        listener.start()
        assert connected.wait(timeout=5), "SSE stream did not connect"

        over_tx = client.post(
            f"{stack.urls['ledger']}/transactions",
            headers=headers,
            json={
                "wallet_id": wallet_id,
                "category_id": cat_id,
                "kind": "expense",
                "amount": "50000",
                "occurred_on": today_str,
                "note": "Vượt ngân sách SSE",
            },
        )
        assert over_tx.status_code == 201, over_tx.text

        sse_dispatch = client.post(
            f"{stack.urls['ledger']}/internal/dispatch",
            headers={"X-Service-Key": stack.internal_key},
        )
        assert sse_dispatch.status_code == 200, sse_dispatch.text

        listener.join(timeout=10)
        assert not sse_errors, sse_errors
        assert len(sse_events) == 1
        assert "Ngân sách SSE" in sse_events[0]["message"]
        assert sse_events[0]["is_read"] == 0
