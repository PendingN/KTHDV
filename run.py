import argparse
import getpass
import importlib
import os
import secrets
import shutil
import socket
import subprocess
import sys
import time
from pathlib import Path

import httpx
import pymysql

from python.common import NAMES, PORT_BASE, ROOT, database, ensure_jwt_keys, execute, initialize, password_hash

MEMBERS = {"1": NAMES[:2], "2": NAMES[2:4], "3": NAMES[4:]}


def php_executable():
    executable = os.getenv("PHP_EXE") or shutil.which("php")
    if not executable and Path("C:/xampp/php/php.exe").is_file():
        executable = "C:/xampp/php/php.exe"
    if not executable:
        raise SystemExit("Không tìm thấy PHP. Đặt biến PHP_EXE trỏ tới php.exe.")
    return executable


def command(name, setup=False):
    if name not in NAMES:
        raise ValueError("Service không hợp lệ")
    host = os.getenv("HOST", "127.0.0.1")
    port = int(os.getenv("PORT_BASE", "8001")) + NAMES.index(name)
    if name in MEMBERS["1"]:
        if setup:
            raise ValueError("Setup Python bằng initialize")
        return [sys.executable, "-m", "uvicorn", f"python.{name}.main:app",
                "--host", host, "--port", str(port), "--log-level", "warning"]
    if name in MEMBERS["2"]:
        node = shutil.which("node")
        if not node:
            raise SystemExit("Cần cài Node.js để chạy thành viên 2.")
        result = [node, str(ROOT / "javascript" / name / "main.js")]
    else:
        router = str(ROOT / "php" / name / "index.php")
        result = [php_executable(), router] if setup else [php_executable(), "-d", "date.timezone=Asia/Ho_Chi_Minh",
                    "-S", f"{host}:{port}", router]
    return result + (["--setup"] if setup else [])


def admin_command():
    node = shutil.which("node")
    if not node:
        raise SystemExit("Cần cài Node.js để chạy trang admin.")
    return [node, str(ROOT / "giao_dien" / "main.js")]


def frontend_command():
    """Cổng giao diện (mọi vai trò): cùng server Node với trang admin nhưng chạy ở FRONTEND_PORT (mặc định 3000)."""
    node = shutil.which("node")
    if not node:
        raise SystemExit("Cần cài Node.js để chạy cổng giao diện.")
    return [node, str(ROOT / "giao_dien" / "main.js"), "--portal"]


DEMO_PASSWORD = "Demo@1234"
# (email, tên, vai trò, mã phòng ban)
DEMO_USERS = (
    ("giamdoc@congty.vn", "Trần Minh Đức", "director", "BGD"),
    ("ketoan@congty.vn", "Lê Thu Hà", "accountant", "KT"),
    ("ketoan2@congty.vn", "Đặng Thu Trang", "accountant", "KT"),
    ("ketoantruong@congty.vn", "Hoàng Minh Tâm", "chief", "KT"),
    ("truongphong.kd@congty.vn", "Phạm Quốc Huy", "manager", "KD"),
    ("nhanvien.kd@congty.vn", "Nguyễn Thị Lan", "employee", "KD"),
    ("truongphong.kth@congty.vn", "Đỗ Văn Nam", "manager", "KTH"),
    ("nhanvien.kth@congty.vn", "Vũ Hoàng Long", "employee", "KTH"),
)


def seed_demo_finance():
    """Số dư đầu kỳ cho quỹ và ngân sách công tác quý hiện tại cho các phòng, chỉ tạo một lần."""
    import datetime
    from python.ledger.main import seed_defaults
    with database("identity") as db:
        departments = {row["code"]: row["id"] for row in execute(db, "SELECT id,code FROM departments").fetchall()}
    with database("ledger") as db:
        seed_defaults(db, 0)
        if execute(db, "SELECT COUNT(*) AS n FROM transactions").fetchone()["n"]:
            return
        today = datetime.date.today()
        category = execute(db, "SELECT id FROM categories WHERE code='CAPITAL'").fetchone()["id"]
        travel = execute(db, "SELECT id FROM categories WHERE code='TRAVEL'").fetchone()["id"]
        for kind, amount in (("bank", 2_000_000_000), ("cash", 200_000_000), ("welfare", 100_000_000), ("reserve", 500_000_000)):
            fund = execute(db, "SELECT id FROM funds WHERE kind=%s ORDER BY id LIMIT 1", (kind,)).fetchone()["id"]
            tx = execute(db, "INSERT INTO transactions(created_by,fund_id,category_id,kind,amount_minor,currency,occurred_on,note,reference) "
                             "VALUES(0,%s,%s,'income',%s,'VND',%s,'Số dư đầu kỳ','DEMO')", (fund, category, amount, today.isoformat()))
            execute(db, "INSERT INTO entries(transaction_id,fund_id,delta_minor) VALUES(%s,%s,%s)", (tx.lastrowid, fund, amount))
    quarter_start = datetime.date(today.year, 3 * ((today.month - 1) // 3) + 1, 1)
    next_quarter = datetime.date(quarter_start.year + (quarter_start.month == 10), (quarter_start.month + 2) % 12 + 1, 1)
    quarter_end = next_quarter - datetime.timedelta(days=1)
    with database("planning") as db:
        for code, limit in (("KD", 60_000_000), ("KTH", 40_000_000)):
            execute(db, "INSERT INTO budgets(name,department_id,category_id,currency,limit_minor,start_on,end_on,threshold,created_by) "
                        "VALUES(%s,%s,%s,'VND',%s,%s,%s,80,0)", (
                            f"Công tác phí Q{(quarter_start.month - 1) // 3 + 1}/{quarter_start.year} - {code}",
                            departments[code], travel, limit, quarter_start.isoformat(), quarter_end.isoformat()))


def seed_demo_recurring():
    """Hai khoản chi định kỳ sắp đến hạn để thấy hệ thống tự tạo đơn ngay khi chạy (chỉ tạo khi chưa có khoản nào)."""
    import datetime
    with database("identity") as db:
        departments = {row["code"]: row["id"] for row in execute(db, "SELECT id,code FROM departments").fetchall()}
        accountant = execute(db, "SELECT id FROM users WHERE email='ketoan@congty.vn'").fetchone()
    with database("ledger") as db:
        categories = {row["code"]: row["id"] for row in execute(db, "SELECT id,code FROM categories WHERE code IS NOT NULL").fetchall()}
    with database("recurring") as db:
        if execute(db, "SELECT COUNT(*) AS n FROM subscriptions").fetchone()["n"]:
            return
        today = datetime.date.today()
        for name, amount, code, category, days in (
            ("Thuê kho hàng Kinh doanh", 25_000_000, "KD", "RENT", 3),
            ("Bản quyền phần mềm thiết kế", 4_500_000, "KTH", "SOFTWARE", 2),
        ):
            due = today + datetime.timedelta(days=days)
            execute(db, "INSERT INTO subscriptions(name,amount_minor,currency,period,next_due,anchor_day,remind_days,category_id,department_id,fund_id,created_by) "
                        "VALUES(%s,%s,'VND','monthly',%s,%s,5,%s,%s,NULL,%s)", (
                            name, amount, due.isoformat(), due.day, categories[category], departments[code], accountant["id"] if accountant else 0))


def seed_demo_extras():
    """Tỷ giá USD/VND để nhập đơn công tác nước ngoài bằng USD, và ngân sách mua sắm quý này (chỉ thêm khi chưa có)."""
    import datetime
    today = datetime.date.today()
    with database("fx") as db:
        if not execute(db, "SELECT id FROM rates WHERE base='USD' AND quote='VND'").fetchone():
            execute(db, "INSERT INTO rates(base,quote,rate,effective_on,source) VALUES('USD','VND',25400,%s,'Tỷ giá mẫu')",
                    (datetime.date(today.year, 1, 1).isoformat(),))
    with database("identity") as db:
        departments = {row["code"]: row["id"] for row in execute(db, "SELECT id,code FROM departments").fetchall()}
    with database("ledger") as db:
        purchase = execute(db, "SELECT id FROM categories WHERE code='PURCHASE'").fetchone()
    if not purchase:
        return
    quarter_start = datetime.date(today.year, 3 * ((today.month - 1) // 3) + 1, 1)
    next_quarter = datetime.date(quarter_start.year + (quarter_start.month == 10), (quarter_start.month + 2) % 12 + 1, 1)
    quarter_end = next_quarter - datetime.timedelta(days=1)
    with database("planning") as db:
        for code, limit in (("KD", 30_000_000), ("KTH", 20_000_000)):
            if execute(db, "SELECT id FROM budgets WHERE department_id=%s AND category_id=%s AND end_on>=%s",
                       (departments[code], purchase["id"], today.isoformat())).fetchone():
                continue
            execute(db, "INSERT INTO budgets(name,department_id,category_id,currency,limit_minor,start_on,end_on,threshold,created_by) "
                        "VALUES(%s,%s,%s,'VND',%s,%s,%s,80,0)", (
                            f"Mua sắm Q{(quarter_start.month - 1) // 3 + 1}/{quarter_start.year} - {code}",
                            departments[code], purchase["id"], limit, quarter_start.isoformat(), quarter_end.isoformat()))


def seed_demo_users():
    """Tạo tài khoản mẫu cho từng vai trò để chạy thử luồng xin và duyệt kinh phí."""
    from python.identity.main import seed_departments
    seed_departments()
    with database("identity") as db:
        departments = {row["code"]: row["id"] for row in execute(db, "SELECT id,code FROM departments").fetchall()}
        for email, name, role, code in DEMO_USERS:
            if execute(db, "SELECT id FROM users WHERE email=%s", (email,)).fetchone():
                continue
            execute(db, "INSERT INTO users(email,name,password,role,department_id) VALUES(%s,%s,%s,%s,%s)", (
                email, name, password_hash(DEMO_PASSWORD), role, departments[code]))
    seed_demo_finance()
    seed_demo_recurring()
    seed_demo_extras()
    print(f"Đã tạo tài khoản mẫu (mật khẩu {DEMO_PASSWORD}):")
    for email, name, role, code in DEMO_USERS:
        print(f"  {role:<10} {email:<28} {name} - {code}")


def check_ports(names, include_ui):
    host = os.getenv("HOST", "127.0.0.1")
    ports = [(name, PORT_BASE + NAMES.index(name)) for name in names]
    if include_ui:
        try:
            ports += [("frontend", int(os.getenv("FRONTEND_PORT", "3000"))),
                      ("admin", int(os.getenv("ADMIN_PORT", "8090")))]
        except ValueError:
            raise SystemExit("FRONTEND_PORT và ADMIN_PORT phải là số nguyên.") from None
    if any(not 1 <= port <= 65535 for _, port in ports):
        raise SystemExit("Cổng phải nằm trong khoảng 1–65535.")
    if len({port for _, port in ports}) != len(ports):
        raise SystemExit("Cấu hình cổng bị trùng giữa các service/giao diện.")

    occupied = []
    for name, port in ports:
        with socket.socket() as probe:
            if hasattr(socket, "SO_EXCLUSIVEADDRUSE"):
                probe.setsockopt(socket.SOL_SOCKET, socket.SO_EXCLUSIVEADDRUSE, 1)
            try:
                probe.bind((host, port))
            except OSError:
                occupied.append(f"{name}: {port}")
    if occupied:
        raise SystemExit(
            "Không khởi động thêm vì các cổng đang được sử dụng: " + ", ".join(occupied)
            + ".\nNếu Finova đã chạy, hãy dùng bản đang mở. Muốn chạy lại, nhấn Ctrl+C ở cửa sổ cũ trước."
            + "\nCó thể đổi PORT_BASE, FRONTEND_PORT và ADMIN_PORT nếu cổng thuộc ứng dụng khác."
        )


def stop_processes(processes):
    for process in processes:
        if process.poll() is None:
            if os.name == "nt":
                subprocess.run(["taskkill", "/PID", str(process.pid), "/T", "/F"], capture_output=True)
            else:
                process.terminate()
    for process in processes:
        try:
            process.wait(timeout=5)
        except subprocess.TimeoutExpired:
            process.kill()
            process.wait()


sys.stdout.reconfigure(encoding="utf-8")
sys.stderr.reconfigure(encoding="utf-8")


def main():
    os.environ.setdefault("PYTHONUTF8", "1")
    parser = argparse.ArgumentParser()
    selection = parser.add_mutually_exclusive_group()
    selection.add_argument("--service", choices=NAMES)
    selection.add_argument("--member", choices=MEMBERS)
    parser.add_argument("--setup", action="store_true", help="Tạo database/bảng của phần được chọn")
    parser.add_argument("--create-admin", action="store_true")
    parser.add_argument("--seed-demo", action="store_true", help="Tạo tài khoản mẫu: giám đốc, kế toán, trưởng phòng, nhân viên")
    parser.add_argument("--email")
    args = parser.parse_args()
    names = [args.service] if args.service else MEMBERS[args.member] if args.member else NAMES
    if args.setup or args.create_admin or args.seed_demo:
        ensure_jwt_keys()
        for name in NAMES if args.create_admin or args.seed_demo else names:
            if name in MEMBERS["1"]:
                app = importlib.import_module(f"python.{name}.main").app
                initialize(name, app.state.schema)
            else:
                subprocess.run(command(name, setup=True), cwd=ROOT, check=True)
        print("Đã tạo database MySQL cho các service được chọn.", flush=True)
        if args.create_admin:
            email = (args.email or input("Email admin: ")).strip().lower()
            password = os.getenv("ADMIN_PASSWORD") or getpass.getpass("Mật khẩu admin (ít nhất 8 ký tự): ")
            from python.identity.main import Register
            payload = Register(email=email, name="Quản trị hệ thống", password=password)
            with database("identity") as db:
                existing = execute(db, "SELECT id,role FROM users WHERE email=%s", (email,)).fetchone()
                if existing:
                    if existing["role"] != "admin":
                        raise SystemExit("Email đã thuộc tài khoản người dùng. Chọn email admin khác.")
                    print("Admin đã tồn tại; giữ nguyên mật khẩu.")
                else:
                    execute(db, "INSERT INTO users(email,name,password,role) VALUES(%s,%s,%s,'admin')", (
                        str(payload.email).lower(), payload.name, password_hash(payload.password)))
                    print("Đã tạo admin. Dùng tài khoản này đăng nhập tại từng service.")
        if args.seed_demo:
            seed_demo_users()
        return

    include_ui = not args.service and not args.member
    frontend = frontend_command() if include_ui else None
    admin = admin_command() if include_ui else None
    commands = [(name, command(name)) for name in names]
    check_ports(names, include_ui)
    try:
        with database() as db:
            execute(db, "SELECT 1")
    except pymysql.MySQLError:
        raise SystemExit("Chưa kết nối được MySQL. Bật MySQL trong XAMPP và kiểm tra config.local.json rồi chạy lại.") from None
    ensure_jwt_keys()
    key_file = ROOT / "data" / "internal.key"
    key_file.parent.mkdir(exist_ok=True)
    if not key_file.exists():
        try:
            with key_file.open("x", encoding="utf-8") as stream:
                stream.write(secrets.token_urlsafe(32))
        except FileExistsError:
            pass
    os.environ.setdefault("INTERNAL_KEY", key_file.read_text(encoding="utf-8").strip())
    # PHP router kết nối database đã setup; Node/Python tự tạo bảng khi khởi động.
    for name in names:
        if name in MEMBERS["3"]:
            subprocess.run(command(name, setup=True), cwd=ROOT, check=True)
    host = os.getenv("HOST", "127.0.0.1")
    connect_host = "127.0.0.1" if host == "0.0.0.0" else host
    processes = []
    try:
        if admin:
            processes.append(subprocess.Popen(admin, cwd=ROOT))
            print(f"admin: http://{connect_host}:{os.getenv('ADMIN_PORT', '8090')}/admin", flush=True)
        for name, service_command in commands:
            port = PORT_BASE + NAMES.index(name)
            processes.append(subprocess.Popen(service_command, cwd=ROOT))
            print(f"{name}: http://{connect_host}:{port}/admin", flush=True)
        if frontend:
            processes.append(subprocess.Popen(frontend, cwd=ROOT))
            print(f"Cổng giao diện: http://{connect_host}:{os.getenv('FRONTEND_PORT', '3000')}", flush=True)
        print("Ctrl+C để dừng. Runner kiểm tra cảnh báo/lịch nhắc của phần đang chạy mỗi 30 giây.", flush=True)
        next_check = time.monotonic() + 5
        with httpx.Client(timeout=15, trust_env=False) as client:
            while all(process.poll() is None for process in processes):
                if not args.service and time.monotonic() >= next_check:
                    for name, path in (("ledger", "/internal/dispatch"), ("recurring", "/internal/reminders/check"), ("planning", "/internal/requests/remind")):
                        if name not in names:
                            continue
                        port = PORT_BASE + NAMES.index(name)
                        try:
                            result = client.post(f"http://{connect_host}:{port}{path}", headers={"X-Service-Key": os.environ["INTERNAL_KEY"]})
                            result.raise_for_status()
                        except httpx.HTTPError:
                            print("Một lượt kiểm tra chưa hoàn tất; sẽ thử lại.", flush=True)
                    next_check = time.monotonic() + 30
                time.sleep(0.5)
        raise SystemExit("Một service đã dừng. Kiểm tra MySQL hoặc cổng đang bị chiếm.")
    except KeyboardInterrupt:
        print("Đang dừng các service...")
    finally:
        stop_processes(processes)


if __name__ == "__main__":
    main()
