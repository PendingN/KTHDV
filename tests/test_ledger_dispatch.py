import asyncio
import datetime
import hashlib
import threading
import unittest
from contextlib import contextmanager
from decimal import Decimal
from unittest.mock import AsyncMock, MagicMock, call, patch

import httpx
import pymysql
from fastapi import HTTPException

from python import common
from python.ledger import main as ledger


class DispatchTests(unittest.IsolatedAsyncioTestCase):
    async def dispatch_events(self, events, error=None, lock_acquired=True):
        lock_handle = (MagicMock(), MagicMock()) if lock_acquired else None
        with (
            patch.object(ledger, "_acquire_dispatch_lock", return_value=lock_handle) as acquire,
            patch.object(ledger, "_release_dispatch_lock") as release,
            patch.object(ledger, "_load_events", return_value=events) as load_events,
            patch.object(ledger, "_mark_sent") as mark_sent,
            patch.object(ledger, "_mark_failed") as mark_failed,
            patch.object(ledger, "peer", new_callable=AsyncMock, side_effect=error) as peer,
        ):
            result = await ledger.dispatch(None)
        return result, peer, load_events, mark_sent, mark_failed, acquire, release

    async def test_evaluates_once_per_user_and_marks_only_selected_events(self):
        events = [{"id": 1, "user_id": 7}, {"id": 2, "user_id": 8}, {"id": 3, "user_id": 7}]
        result, peer, load_events, mark_sent, mark_failed, acquire, release = await self.dispatch_events(events)
        self.assertEqual(result, {"processed": 3})
        self.assertEqual(peer.await_args_list, [
            call("planning", "POST", "/internal/evaluate/7"),
            call("planning", "POST", "/internal/evaluate/8"),
        ])
        self.assertEqual(mark_sent.call_args_list, [call([1, 3]), call([2])])
        mark_failed.assert_not_called()
        acquire.assert_called_once_with()
        load_events.assert_called_once_with()
        release.assert_called_once()

    async def test_failure_marks_failed_and_other_users_continue(self):
        events = [{"id": 1, "user_id": 7}, {"id": 2, "user_id": 7}, {"id": 3, "user_id": 8}]
        result, peer, _, mark_sent, mark_failed, _, release = await self.dispatch_events(
            events, [RuntimeError("offline"), None]
        )
        self.assertEqual(result, {"processed": 3})
        self.assertEqual(peer.await_count, 2)
        mark_failed.assert_called_once_with([1, 2], "offline")
        mark_sent.assert_called_once_with([3])
        release.assert_called_once()

    async def test_error_is_bounded_to_database_column(self):
        _, _, _, _, mark_failed, _, _ = await self.dispatch_events(
            [{"id": 1, "user_id": 7}], RuntimeError("x" * 500)
        )
        mark_failed.assert_called_once_with([1], "x" * 300)

    async def test_empty_batch_makes_no_calls_or_updates(self):
        result, peer, _, mark_sent, mark_failed, _, release = await self.dispatch_events([])
        self.assertEqual(result, {"processed": 0})
        peer.assert_not_awaited()
        mark_sent.assert_not_called()
        mark_failed.assert_not_called()
        release.assert_called_once()

    async def test_lock_not_acquired_returns_zero_without_processing(self):
        result, peer, load_events, mark_sent, mark_failed, acquire, release = await self.dispatch_events(
            [{"id": 1, "user_id": 7}], lock_acquired=False
        )
        self.assertEqual(result, {"processed": 0})
        acquire.assert_called_once_with()
        load_events.assert_not_called()
        peer.assert_not_awaited()
        mark_sent.assert_not_called()
        mark_failed.assert_not_called()
        release.assert_not_called()

    async def test_lock_uses_same_connection_for_get_and_release_even_on_error(self):
        conn = MagicMock(name="lock_conn")
        ctx = MagicMock()
        ctx.__enter__.return_value = conn
        executed = []

        def fake_execute(db, sql, args=()):
            executed.append((db, sql, args))
            cursor = MagicMock()
            cursor.fetchone.return_value = {"locked": 1}
            return cursor

        with (
            patch.object(ledger, "database", return_value=ctx),
            patch.object(ledger, "execute", side_effect=fake_execute),
            patch.object(ledger, "_load_events", side_effect=RuntimeError("boom")),
        ):
            with self.assertRaisesRegex(RuntimeError, "boom"):
                await ledger.dispatch(None)

        self.assertEqual(len(executed), 2)
        self.assertIn("GET_LOCK", executed[0][1])
        self.assertIn("RELEASE_LOCK", executed[1][1])
        self.assertIs(executed[0][0], conn)
        self.assertIs(executed[1][0], conn)
        ctx.__exit__.assert_called_once_with(None, None, None)

    async def test_lock_rejection_closes_connection_immediately(self):
        conn = MagicMock(name="lock_conn")
        ctx = MagicMock()
        ctx.__enter__.return_value = conn

        def fake_execute(db, sql, args=()):
            cursor = MagicMock()
            cursor.fetchone.return_value = {"locked": 0}
            return cursor

        with (
            patch.object(ledger, "database", return_value=ctx),
            patch.object(ledger, "execute", side_effect=fake_execute),
        ):
            self.assertIsNone(ledger._acquire_dispatch_lock())

        ctx.__exit__.assert_called_once_with(None, None, None)

    async def test_thirty_failing_events_do_not_block_thirty_first_event(self):
        now = datetime.datetime(2026, 12, 5, 12, 0, 0)
        queue = [
            {"id": idx, "user_id": 100 + idx, "sent": 0, "attempts": 0, "next_try_at": now, "last_error": ""}
            for idx in range(1, 31)
        ] + [
            {"id": 31, "user_id": 999, "sent": 0, "attempts": 0, "next_try_at": now, "last_error": ""}
        ]

        def fake_load():
            ready = [
                {"id": row["id"], "user_id": row["user_id"]}
                for row in queue
                if row["sent"] == 0 and row["attempts"] < ledger.MAX_DISPATCH_ATTEMPTS and row["next_try_at"] <= now
            ]
            return sorted(ready, key=lambda r: r["id"])[:30]

        def fake_mark_sent(ids):
            for row in queue:
                if row["id"] in ids:
                    row["sent"] = 1
                    row["last_error"] = ""

        def fake_mark_failed(ids, err):
            for row in queue:
                if row["id"] in ids:
                    row["attempts"] += 1
                    row["next_try_at"] = now + datetime.timedelta(seconds=30 * (2 ** row["attempts"]))
                    row["last_error"] = err[:300]

        async def fake_peer(service, method, path):
            if path == "/internal/evaluate/999":
                return {"ok": True}
            raise RuntimeError("planning error for user")

        with (
            patch.object(ledger, "_acquire_dispatch_lock", return_value=(MagicMock(), MagicMock())),
            patch.object(ledger, "_release_dispatch_lock"),
            patch.object(ledger, "_load_events", side_effect=fake_load),
            patch.object(ledger, "_mark_sent", side_effect=fake_mark_sent),
            patch.object(ledger, "_mark_failed", side_effect=fake_mark_failed),
            patch.object(ledger, "peer", side_effect=fake_peer),
        ):
            first = await ledger.dispatch(None)
            second = await ledger.dispatch(None)

        self.assertEqual(first, {"processed": 30})
        self.assertEqual(second, {"processed": 1})
        for row in queue[:30]:
            self.assertEqual(row["sent"], 0)
            self.assertEqual(row["attempts"], 1)
            self.assertEqual(row["next_try_at"], now + datetime.timedelta(seconds=60))
            self.assertEqual(row["last_error"], "planning error for user")
        self.assertEqual(queue[30]["sent"], 1)
        self.assertEqual(queue[30]["attempts"], 0)


class OutboxHelperSqlTests(unittest.TestCase):
    def test_load_events_filters_attempts_and_next_try_at(self):
        db = MagicMock()
        with (
            patch.object(ledger, "database", return_value=db),
            patch.object(ledger, "rows", return_value=[{"id": 5, "user_id": 2}]) as rows_mock,
        ):
            result = ledger._load_events()
        self.assertEqual(result, [{"id": 5, "user_id": 2}])
        sql = rows_mock.call_args.args[1]
        self.assertIn("sent=0", sql)
        self.assertIn("attempts<%s", sql)
        self.assertIn("next_try_at<=NOW()", sql)
        self.assertIn("ORDER BY id LIMIT 30", sql)

    def test_mark_failed_increments_attempts_and_applies_exponential_backoff(self):
        db = MagicMock()
        with (
            patch.object(ledger, "database", return_value=db),
            patch.object(ledger, "many") as many_mock,
        ):
            ledger._mark_failed([11, 12], "e" * 400)
        sql = many_mock.call_args.args[1]
        params = many_mock.call_args.args[2]
        self.assertIn("attempts=attempts+1", sql)
        self.assertIn("next_try_at=DATE_ADD(NOW()", sql)
        self.assertIn("POW(2", sql)
        self.assertEqual(params, [("e" * 300, 11), ("e" * 300, 12)])

    def test_migrate_pending_events_alters_legacy_table_and_index(self):
        db = MagicMock()
        executed = []
        with (
            patch.object(ledger, "database", return_value=db),
            patch.object(
                ledger,
                "rows",
                side_effect=[
                    [{"COLUMN_NAME": "id"}, {"COLUMN_NAME": "user_id"}, {"COLUMN_NAME": "sent"}, {"COLUMN_NAME": "last_error"}],
                    [
                        {"INDEX_NAME": "idx_pending_sent", "COLUMN_NAME": "sent"},
                        {"INDEX_NAME": "idx_pending_sent", "COLUMN_NAME": "id"},
                    ],
                ],
            ),
            patch.object(ledger, "execute", side_effect=lambda _db, sql, _args=(): executed.append(sql)),
        ):
            ledger.migrate_pending_events()

        self.assertEqual(len(executed), 4)
        self.assertIn("ADD COLUMN attempts", executed[0])
        self.assertIn("ADD COLUMN next_try_at", executed[1])
        self.assertIn("DROP INDEX idx_pending_sent", executed[2])
        self.assertIn("ADD INDEX idx_pending_sent (sent, next_try_at, id)", executed[3])

    def test_migrate_pending_events_is_noop_when_schema_is_current(self):
        db = MagicMock()
        executed = []
        with (
            patch.object(ledger, "database", return_value=db),
            patch.object(
                ledger,
                "rows",
                side_effect=[
                    [
                        {"COLUMN_NAME": "id"},
                        {"COLUMN_NAME": "user_id"},
                        {"COLUMN_NAME": "sent"},
                        {"COLUMN_NAME": "attempts"},
                        {"COLUMN_NAME": "next_try_at"},
                        {"COLUMN_NAME": "last_error"},
                    ],
                    [
                        {"INDEX_NAME": "idx_pending_sent", "COLUMN_NAME": "sent"},
                        {"INDEX_NAME": "idx_pending_sent", "COLUMN_NAME": "next_try_at"},
                        {"INDEX_NAME": "idx_pending_sent", "COLUMN_NAME": "id"},
                    ],
                ],
            ),
            patch.object(ledger, "execute", side_effect=lambda _db, sql, _args=(): executed.append(sql)),
        ):
            ledger.migrate_pending_events()

        self.assertEqual(executed, [])

    def test_admin_retry_pending_event_resets_attempts_and_handles_missing_or_sent(self):
        db = MagicMock()
        executed = []

        def fake_execute(_db, sql, args=()):
            executed.append((sql, args))
            cursor = MagicMock()
            cursor.fetchone.return_value = {"id": 9, "sent": 0}
            return cursor

        with (
            patch.object(ledger, "database", return_value=db),
            patch.object(ledger, "execute", side_effect=fake_execute),
        ):
            res = ledger.retry_pending_event(9, {"id": 1, "role": "admin"})
        self.assertEqual(res, {"id": 9, "attempts": 0, "retried": True})
        self.assertIn("attempts=0,next_try_at=NOW()", executed[1][0])

        cursor_sent = MagicMock()
        cursor_sent.fetchone.return_value = {"id": 9, "sent": 1}
        with (
            patch.object(ledger, "database", return_value=db),
            patch.object(ledger, "execute", return_value=cursor_sent),
        ):
            with self.assertRaises(HTTPException) as ctx:
                ledger.retry_pending_event(9, {"id": 1, "role": "admin"})
            self.assertEqual(ctx.exception.status_code, 409)

        cursor_missing = MagicMock()
        cursor_missing.fetchone.return_value = None
        with (
            patch.object(ledger, "database", return_value=db),
            patch.object(ledger, "execute", return_value=cursor_missing),
        ):
            with self.assertRaises(HTTPException) as ctx:
                ledger.retry_pending_event(999, {"id": 1, "role": "admin"})
            self.assertEqual(ctx.exception.status_code, 404)

    def test_internal_expense_totals_aggregates_and_casts_decimal(self):
        db = MagicMock()
        with (
            patch.object(ledger, "database", return_value=db),
            patch.object(
                ledger,
                "rows",
                return_value=[{"category_id": 3, "currency": "VND", "total_minor": Decimal("50000")}],
            ) as rows_mock,
        ):
            result = ledger.internal_expense_totals(
                7, None, datetime.date(2026, 10, 1), datetime.date(2026, 10, 31)
            )
        self.assertEqual(result, [{"category_id": 3, "currency": "VND", "total_minor": 50000}])
        self.assertIn("SUM(amount_minor)", rows_mock.call_args.args[1])
        self.assertIn("kind='expense'", rows_mock.call_args.args[1])


class ConcurrentIdempotencyTests(unittest.TestCase):
    def test_two_concurrent_threads_same_key_return_same_id_with_single_row(self):
        lock = threading.Lock()
        barrier = threading.Barrier(2)
        committed_rows: dict[tuple[int, str], dict] = {}
        next_id = {"value": 100}

        class FakeConn:
            def __init__(self):
                self.snapshot = {}
                self.staged = None

            def rollback(self):
                self.staged = None

            def commit(self):
                if self.staged is not None:
                    with lock:
                        key = (self.staged["user_id"], self.staged["request_key"])
                        committed_rows[key] = self.staged
                    self.staged = None

        @contextmanager
        def fake_database(_name):
            conn = FakeConn()
            try:
                yield conn
                conn.commit()
            except BaseException:
                conn.rollback()
                raise

        def fake_execute(conn, sql, args=()):
            cursor = MagicMock()
            if sql == "START TRANSACTION":
                with lock:
                    conn.snapshot = dict(committed_rows)
                return cursor
            if "FROM transactions WHERE user_id=%s AND request_key=%s" in sql:
                cursor.fetchone.return_value = conn.snapshot.get((args[0], args[1]))
                return cursor
            raise AssertionError(f"Unexpected SQL: {sql}")

        def fake_insert(conn, current_id, payload, key=None, request_hash=None):
            # Force both threads past the initial SELECT before either inserts.
            barrier.wait(timeout=5)
            with lock:
                composite = (current_id, key)
                if composite in committed_rows:
                    raise pymysql.IntegrityError(1062, "Duplicate entry")
                tx_id = next_id["value"]
                next_id["value"] += 1
                row = {
                    "id": tx_id,
                    "user_id": current_id,
                    "request_key": key,
                    "request_hash": request_hash,
                    "amount_minor": 50000,
                    "currency": "VND",
                }
                committed_rows[composite] = row
                return {"id": tx_id, "amount_minor": 50000, "currency": "VND"}

        payload = ledger.Transaction(
            wallet_id=1,
            category_id=2,
            kind="expense",
            amount=Decimal("50000"),
            occurred_on=datetime.date(2026, 10, 5),
            note="Cafe",
        )
        results = []
        errors = []

        def worker():
            try:
                res = ledger.create_transaction(payload, {"id": 7}, idempotency_key="race-key-1")
                results.append(res)
            except BaseException as exc:
                errors.append(exc)

        with (
            patch.object(ledger, "database", side_effect=fake_database),
            patch.object(ledger, "execute", side_effect=fake_execute),
            patch.object(ledger, "insert_transaction", side_effect=fake_insert),
        ):
            t1 = threading.Thread(target=worker)
            t2 = threading.Thread(target=worker)
            t1.start()
            t2.start()
            t1.join(timeout=5)
            t2.join(timeout=5)

        self.assertEqual(errors, [])
        self.assertEqual(len(results), 2)
        self.assertEqual(results[0]["id"], results[1]["id"])
        self.assertEqual(len(committed_rows), 1)

    def test_integrity_error_with_different_payload_hash_returns_409(self):
        payload = ledger.Transaction(
            wallet_id=1,
            category_id=2,
            kind="expense",
            amount=Decimal("60000"),
            occurred_on=datetime.date(2026, 10, 5),
            note="Different",
        )
        different_hash = hashlib.sha256(b"other").hexdigest()
        conn = MagicMock()
        ctx = MagicMock()
        ctx.__enter__.return_value = conn

        select_results = [
            None,
            {"id": 55, "amount_minor": 50000, "currency": "VND", "request_hash": different_hash},
        ]

        def fake_execute(_db, sql, _args=()):
            cursor = MagicMock()
            if "SELECT * FROM transactions" in sql:
                cursor.fetchone.return_value = select_results.pop(0)
            return cursor

        with (
            patch.object(ledger, "database", return_value=ctx),
            patch.object(ledger, "execute", side_effect=fake_execute),
            patch.object(ledger, "insert_transaction", side_effect=pymysql.IntegrityError(1062, "dup")),
        ):
            with self.assertRaises(HTTPException) as exc_ctx:
                ledger.create_transaction(payload, {"id": 7}, idempotency_key="race-key-conflict")

        self.assertEqual(exc_ctx.exception.status_code, 409)
        conn.rollback.assert_called()


class SharedHttpClientTests(unittest.IsolatedAsyncioTestCase):
    async def test_lifespan_shares_single_httpx_client_and_closes_on_shutdown(self):
        app = common.service("ledger", "", {}, [])
        async with app.router.lifespan_context(app):
            shared = app.state.http_client
            self.assertIsInstance(shared, httpx.AsyncClient)
            self.assertFalse(shared.is_closed)

            response = httpx.Response(200, json={"ok": True})
            with (
                patch.object(shared, "request", new_callable=AsyncMock, return_value=response) as req_mock,
                patch.object(common.httpx, "AsyncClient", side_effect=AssertionError("must reuse shared client")),
            ):
                first = await common.peer("planning", "POST", "/internal/evaluate/1")
                second = await common.peer("planning", "POST", "/internal/evaluate/2")

            self.assertEqual(first, {"ok": True})
            self.assertEqual(second, {"ok": True})
            self.assertEqual(req_mock.await_count, 2)

        self.assertTrue(shared.is_closed)
