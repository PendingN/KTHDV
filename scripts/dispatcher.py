"""Vòng lặp độc lập gọi kiểm tra sự kiện Ledger và lịch nhắc Recurring định kỳ."""

import argparse
import os
import secrets
import signal
import sys
import time
from pathlib import Path

import httpx

ROOT = Path(__file__).resolve().parent.parent


def _resolve_internal_key() -> str:
    key = os.getenv("INTERNAL_KEY", "").strip()
    if key:
        return key
    key_file = ROOT / "data" / "internal.key"
    if key_file.is_file():
        return key_file.read_text(encoding="utf-8").strip()
    raise SystemExit("Thiếu INTERNAL_KEY để gọi endpoint nội bộ.")


def _dispatch_interval() -> float:
    raw = os.getenv("DISPATCH_INTERVAL", "5").strip()
    try:
        interval = float(raw)
    except ValueError as exc:
        raise SystemExit(f"DISPATCH_INTERVAL không hợp lệ: {raw}") from exc
    if interval <= 0:
        raise SystemExit("DISPATCH_INTERVAL phải lớn hơn 0.")
    return interval


def dispatch_once(
    client: httpx.Client,
    ledger_url: str,
    recurring_url: str,
    internal_key: str,
    planning_url: str | None = None,
) -> dict[str, dict | None]:
    """Một lượt: sự kiện Ledger, lịch nhắc Recurring và (nếu có) nhắc đơn bị treo ở Planning."""
    targets = [
        ("ledger", f"{ledger_url.rstrip('/')}/internal/dispatch"),
        ("recurring", f"{recurring_url.rstrip('/')}/internal/reminders/check"),
    ]
    if planning_url:
        targets.append(("planning", f"{planning_url.rstrip('/')}/internal/requests/remind"))
    results: dict[str, dict | None] = {}
    for name, url in targets:
        headers = {
            "X-Service-Key": internal_key,
            "X-Request-ID": secrets.token_hex(8),
        }
        try:
            response = client.post(url, headers=headers)
            response.raise_for_status()
            results[name] = response.json()
        except (httpx.HTTPError, ValueError) as exc:
            print(f"[dispatcher] {name} ({url}) chưa hoàn tất: {exc}", flush=True)
            results[name] = None
    return results


def main() -> None:
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8")
    if hasattr(sys.stderr, "reconfigure"):
        sys.stderr.reconfigure(encoding="utf-8")

    parser = argparse.ArgumentParser(description="Chạy vòng lặp dispatch nội bộ cho Ledger và Recurring.")
    parser.add_argument("--once", action="store_true", help="Chỉ chạy một lượt rồi thoát.")
    args = parser.parse_args()

    ledger_url = os.getenv("LEDGER_URL", "http://127.0.0.1:8002").rstrip("/")
    recurring_url = os.getenv("RECURRING_URL", "http://127.0.0.1:8004").rstrip("/")
    planning_url = os.getenv("PLANNING_URL", "http://127.0.0.1:8003").rstrip("/")
    internal_key = _resolve_internal_key()
    interval = _dispatch_interval()

    running = True

    def _stop(_signum, _frame):
        nonlocal running
        running = False

    signal.signal(signal.SIGINT, _stop)
    if hasattr(signal, "SIGTERM"):
        signal.signal(signal.SIGTERM, _stop)

    with httpx.Client(timeout=15, trust_env=False) as client:
        while running:
            dispatch_once(client, ledger_url, recurring_url, internal_key, planning_url)
            if args.once:
                break
            deadline = time.monotonic() + interval
            while running and time.monotonic() < deadline:
                time.sleep(min(0.5, max(0.0, deadline - time.monotonic())))


if __name__ == "__main__":
    main()
