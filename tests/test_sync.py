import base64
import contextlib
import http.client
import io
import json
import tempfile
import threading
import time
import unittest
import urllib.error
import urllib.parse
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any
from unittest import mock

from boardroom import asks, sync, tokens
from boardroom.server import build_server
from boardroom.store import open_store
from boardroom.sync import (
    ensure_sync_schema,
    feed_cursor,
    flush_outbox,
    list_records,
    pull_feed,
    queue_ask_resolved,
    refused_resolution,
    sync_status,
    record,
    sync_once,
)
from boardroom.workbench import WorkbenchClient, WorkbenchError, client_from_environment

TOKEN = "test-token-not-a-secret"
T0 = 1797660000.0  # 2026-12-19T06:00:00Z, Workbench stores times as Unix seconds


class FakeWorkbench:
    """Workbench's Boardroom contract in memory (docs/agents.md, workbench/sync_feed.py at Workbench 1a48280).

    GET /api/boardroom/sync?cursor=&limit= returns tasks changed after the cursor (by updated_at, then id),
    new events (by id) and new runs (by recorded_at, agent, run_key), the next cursor and `more`.
    POST /api/boardroom/asks/{id}/resolve takes {"version", "outcome", "approver", "telegram_user_id"}.
    Every other path is a 404, as in Workbench.
    """

    def __init__(self) -> None:
        self.tasks: dict[str, dict[str, Any]] = {}
        self.events: list[dict[str, Any]] = []
        self.runs: list[dict[str, Any]] = []
        self.resolutions: list[tuple[str, dict[str, Any]]] = []
        self.requests: list[tuple[str, str, str | None]] = []
        self.issued: list[str] = []
        self.resolve_status: int | None = None
        self.open_asks: list[dict[str, Any]] = []
        self.open_asks_status = 200
        self.feed_status = 200
        self.lock = threading.Lock()
        fake = self

        class Handler(BaseHTTPRequestHandler):
            def do_GET(self) -> None:
                fake.requests.append(("GET", self.path, self.headers.get("Authorization")))
                parsed = urllib.parse.urlparse(self.path)
                if parsed.path == "/api/boardroom/asks":
                    self.reply(fake.open_asks_status, {"items": fake.open_asks})
                    return
                if parsed.path != "/api/boardroom/sync":
                    self.reply(404, {"error": "Not found"})
                    return
                if fake.feed_status != 200:
                    self.reply(fake.feed_status, {"error": "not accepted"})
                    return
                query = dict(urllib.parse.parse_qsl(parsed.query))
                try:
                    body = fake.feed(query.get("cursor"), int(query.get("limit", "200")))
                except (ValueError, KeyError):
                    self.reply(400, {"error": "cursor is not one this feed issued"})
                    return
                self.reply(200, body)

            def do_POST(self) -> None:
                fake.requests.append(("POST", self.path, self.headers.get("Authorization")))
                body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
                parts = urllib.parse.urlparse(self.path).path.split("/")
                if len(parts) != 6 or parts[1:4] != ["api", "boardroom", "asks"] or parts[5] != "resolve":
                    self.reply(404, {"error": "Not found"})
                    return
                if fake.resolve_status:
                    self.reply(fake.resolve_status, {"error": "not accepted"})
                    return
                fake.resolutions.append((urllib.parse.unquote(parts[4]), body))
                self.reply(200, {"id": "BR-1", "kind": "ask_resolution"})

            def reply(self, status: int, body: dict[str, Any]) -> None:
                payload = json.dumps(body).encode("utf-8")
                self.send_response(status)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(payload)))
                self.end_headers()
                self.wfile.write(payload)

            def log_message(self, format: str, *args: object) -> None:
                return

        self.server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.url = f"http://127.0.0.1:{self.server.server_address[1]}"
        threading.Thread(target=self.server.serve_forever, daemon=True).start()

    def feed(self, cursor: str | None, limit: int) -> dict[str, Any]:
        if cursor:
            position = json.loads(base64.urlsafe_b64decode(cursor.encode()))
            position = {"task": tuple(position["task"]), "event": int(position["event"]), "run": tuple(position["run"])}
        else:
            position = {"task": (0.0, ""), "event": 0, "run": (0.0, "", "")}
        with self.lock:
            tasks = sorted((t for t in self.tasks.values() if (t["updated_at"], t["id"]) > position["task"]),
                           key=lambda t: (t["updated_at"], t["id"]))
            events = [e for e in self.events if e["id"] > position["event"]]
            runs = sorted((r for r in self.runs if (r["recorded_at"], r["agent"], r["run_key"]) > position["run"]),
                          key=lambda r: (r["recorded_at"], r["agent"], r["run_key"]))
        more = any(len(rows) > limit for rows in (tasks, events, runs))
        tasks, events, runs = tasks[:limit], events[:limit], runs[:limit]
        if tasks:
            position["task"] = (tasks[-1]["updated_at"], tasks[-1]["id"])
        if events:
            position["event"] = events[-1]["id"]
        if runs:
            position["run"] = (runs[-1]["recorded_at"], runs[-1]["agent"], runs[-1]["run_key"])
        next_cursor = base64.urlsafe_b64encode(json.dumps(position, sort_keys=True).encode()).decode()
        self.issued.append(next_cursor)
        return {"tasks": tasks, "events": events, "runs": runs, "cursor": next_cursor, "more": more}

    def put_task(self, task_id: str, updated_at: float, **fields: Any) -> None:
        with self.lock:
            self.tasks[task_id] = {"id": task_id, "updated_at": updated_at, **fields}

    def add_event(self, task_id: str, kind: str, created_at: float, **fields: Any) -> int:
        with self.lock:
            event_id = len(self.events) + 1
            self.events.append({"id": event_id, "task_id": task_id, "kind": kind, "actor": "agent", "body": "{}",
                                "created_at": created_at, **fields})
            return event_id

    def add_run(self, agent: str, run_key: str, recorded_at: float, **fields: Any) -> None:
        with self.lock:
            self.runs.append({"agent": agent, "run_key": run_key, "recorded_at": recorded_at, "turns": 3, **fields})

    def sync_gets(self) -> list[dict[str, str]]:
        return [dict(urllib.parse.parse_qsl(urllib.parse.urlparse(path).query))
                for method, path, _ in self.requests if method == "GET"]

    def close(self) -> None:
        self.server.shutdown()
        self.server.server_close()


class SyncTestCase(unittest.TestCase):
    def setUp(self) -> None:
        self.workbench = FakeWorkbench()
        self.client = WorkbenchClient(self.workbench.url, TOKEN, timeout=5)
        self.connection = open_store(":memory:")
        ensure_sync_schema(self.connection)

    def tearDown(self) -> None:
        self.workbench.close()
        self.connection.close()

    def count(self, resource: str) -> int:
        return self.connection.execute(
            "SELECT COUNT(*) FROM workbench_records WHERE resource = ?", (resource,)
        ).fetchone()[0]


class FeedContractTest(SyncTestCase):
    """BOARDROOM-14: Workbench serves GET /api/boardroom/sync, not /api/v1/sync/{resource}."""

    def test_pulls_tasks_events_and_runs_from_the_boardroom_sync_route(self) -> None:
        self.workbench.put_task("BENCH-1", T0, title="first")
        self.workbench.add_event("BENCH-1", "claimed", T0 + 1)
        self.workbench.add_event("BENCH-1", "dispatch", T0 + 2)
        self.workbench.add_run("bullpen", "run-1", T0 + 3, outcome="done")

        result = sync_once(self.connection, self.client)

        self.assertEqual(result["status"], "ok", result["errors"])
        self.assertEqual(record(self.connection, "tasks", "BENCH-1")["title"], "first")
        self.assertEqual(record(self.connection, "task_events", "1")["kind"], "claimed")
        self.assertEqual(record(self.connection, "usage", "2")["kind"], "dispatch")
        self.assertIsNone(record(self.connection, "usage", "1"))
        self.assertEqual(record(self.connection, "run_metrics", "bullpen:run-1")["outcome"], "done")
        self.assertEqual(result["records"]["tasks"], 1)
        self.assertEqual(result["records"]["task_events"], 2)
        self.assertEqual(result["records"]["run_metrics"], 1)
        paths = {urllib.parse.urlparse(path).path for _, path, _ in self.workbench.requests}
        self.assertEqual(paths, {"/api/boardroom/sync"})
        self.assertTrue(all(auth == f"Bearer {TOKEN}" for _, _, auth in self.workbench.requests))

    def test_stores_the_returned_cursor_and_sends_it_back_next_time(self) -> None:
        self.workbench.put_task("BENCH-1", T0, status="ready")

        pull_feed(self.connection, self.client)

        self.assertNotIn("cursor", self.workbench.sync_gets()[0])
        self.assertEqual(feed_cursor(self.connection), self.workbench.issued[-1])
        issued = self.workbench.issued[-1]
        self.workbench.put_task("BENCH-1", T0 + 60, status="done")

        self.assertEqual(pull_feed(self.connection, self.client)["tasks"], 1)

        self.assertEqual(self.workbench.sync_gets()[-1]["cursor"], issued)
        self.assertEqual(record(self.connection, "tasks", "BENCH-1")["status"], "done")
        self.assertEqual(feed_cursor(self.connection), self.workbench.issued[-1])

    def test_an_idle_pull_stores_nothing_and_keeps_the_cursor(self) -> None:
        self.workbench.add_event("BENCH-1", "claimed", T0)
        pull_feed(self.connection, self.client)
        cursor = feed_cursor(self.connection)

        self.assertEqual(sum(pull_feed(self.connection, self.client).values()), 0)
        self.assertEqual(feed_cursor(self.connection), cursor)

    def test_more_pages_are_followed_until_workbench_says_no_more(self) -> None:
        for number in range(7):
            self.workbench.add_event(f"BENCH-{number}", "claimed", T0)
            self.workbench.put_task(f"BENCH-{number}", T0)

        counts = pull_feed(self.connection, self.client, page_size=3)

        self.assertEqual((counts["tasks"], counts["task_events"]), (7, 7))
        self.assertEqual((self.count("tasks"), self.count("task_events")), (7, 7))
        self.assertEqual([get["limit"] for get in self.workbench.sync_gets()], ["3", "3", "3"])

    def test_event_ids_crossing_a_digit_boundary_are_all_stored_and_listed_by_number(self) -> None:
        for _ in range(15):
            self.workbench.add_event("BENCH-1", "claimed", T0)

        pull_feed(self.connection, self.client, page_size=4)

        self.assertEqual(self.count("task_events"), 15)
        listed = [item["id"] for item in list_records(self.connection, "task_events", 3)]
        self.assertEqual(listed, [15, 14, 13])

    def test_times_are_stored_as_sortable_utc_text(self) -> None:
        self.workbench.put_task("BENCH-1", T0)
        pull_feed(self.connection, self.client)
        stored = self.connection.execute("SELECT updated_at FROM workbench_records").fetchone()[0]
        self.assertEqual(stored, "2026-12-19T06:00:00.000000Z")

    def test_a_page_with_a_bad_record_stores_nothing_and_keeps_the_cursor(self) -> None:
        self.workbench.add_event("BENCH-1", "claimed", T0)
        pull_feed(self.connection, self.client)
        cursor = feed_cursor(self.connection)
        self.workbench.put_task("BENCH-2", T0)
        self.workbench.runs.append({"agent": "bullpen"})

        with self.assertRaises(WorkbenchError):
            pull_feed(self.connection, self.client)

        self.assertEqual(feed_cursor(self.connection), cursor)
        self.assertIsNone(record(self.connection, "tasks", "BENCH-2"))

    def test_a_failed_pull_is_logged_and_the_outbox_still_flushes(self) -> None:
        self.workbench.runs.append({"agent": "bullpen"})
        queue_ask_resolved(self.connection, "BR-7", 1, "approved", "111")

        result = sync_once(self.connection, self.client)

        self.assertEqual(result["status"], "error")
        self.assertEqual(result["asks_sent"], 1)
        status = self.connection.execute("SELECT status FROM sync_runs ORDER BY id DESC").fetchone()[0]
        self.assertEqual(status, "error")


class AskResolvedTest(SyncTestCase):
    """BOARDROOM-14: resolutions go to POST /api/boardroom/asks/{id}/resolve, not POST /api/v1/events."""

    def test_resolution_is_posted_to_the_ask_resolve_route_once(self) -> None:
        queue_ask_resolved(self.connection, "BR-12", 2, "approved", "111", "kevin")

        self.assertEqual(flush_outbox(self.connection, self.client), 1)
        self.assertEqual(flush_outbox(self.connection, self.client), 0)

        self.assertEqual(self.workbench.resolutions,
                         [("BR-12", {"version": 2, "outcome": "approved", "approver": "111",
                                     "telegram_user_id": "111"})])
        self.assertEqual([path for method, path, _ in self.workbench.requests if method == "POST"],
                         ["/api/boardroom/asks/BR-12/resolve"])

    def test_the_ask_id_is_quoted_into_one_path_segment(self) -> None:
        queue_ask_resolved(self.connection, "a/b?c", 1, "rejected", "111")

        self.assertEqual(flush_outbox(self.connection, self.client), 1)

        self.assertEqual(self.workbench.resolutions[0][0], "a/b?c")

    def test_failed_post_is_retried_on_the_next_run(self) -> None:
        queue_ask_resolved(self.connection, "BR-2", 1, "approved", "111")
        self.workbench.resolve_status = 503

        self.assertEqual(flush_outbox(self.connection, self.client), 0)
        attempts, error = self.connection.execute("SELECT attempts, last_error FROM workbench_outbox").fetchone()
        self.assertEqual(attempts, 1)
        self.assertIn("503", error)
        self.assertNotIn(TOKEN, error)

        self.workbench.resolve_status = None
        self.assertEqual(flush_outbox(self.connection, self.client), 1)
        self.assertEqual([ask_id for ask_id, _ in self.workbench.resolutions], ["BR-2"])

    def resolve_posts(self) -> int:
        return sum(1 for method, _, _ in self.workbench.requests if method == "POST")

    def flush_twice(self) -> str:
        log = io.StringIO()
        with contextlib.redirect_stderr(log):
            self.assertEqual(flush_outbox(self.connection, self.client), 0)
            self.assertEqual(flush_outbox(self.connection, self.client), 0)
        return "".join(line for line in log.getvalue().splitlines(keepends=True) if "workbench refused" in line)

    def test_a_refusal_is_sent_once_logged_once_and_left_alone(self) -> None:
        queue_ask_resolved(self.connection, "BR-4", 1, "approved", "111")
        self.workbench.resolve_status = 403

        log = self.flush_twice()
        self.workbench.resolve_status = None
        self.assertEqual(flush_outbox(self.connection, self.client), 0)

        self.assertEqual(self.resolve_posts(), 1)
        self.assertEqual(log, "workbench refused ask 'BR-4': HTTP 403; not retrying\n")
        sent_at, failed_at, error = self.connection.execute(
            "SELECT sent_at, failed_at, last_error FROM workbench_outbox").fetchone()
        self.assertIsNone(sent_at)
        self.assertIsNotNone(failed_at)
        self.assertIn("403", error)
        self.assertEqual(sync_status(self.connection)["outbox_pending"], 0)

    def test_an_ask_id_with_a_line_break_cannot_add_a_log_line(self) -> None:
        queue_ask_resolved(self.connection, "BR-8\nworkbench refused ask BR-9", 1, "approved", "111")
        self.workbench.resolve_status = 403

        self.assertEqual(self.flush_twice(),
                         "workbench refused ask 'BR-8\\nworkbench refused ask BR-9': HTTP 403; not retrying\n")

    def test_a_transient_status_is_sent_again(self) -> None:
        for status in (401, 408, 429, 500, 503):
            with self.subTest(status=status):
                self.connection.execute("DELETE FROM workbench_outbox")
                self.workbench.requests.clear()
                queue_ask_resolved(self.connection, "BR-5", 1, "approved", "111")
                self.workbench.resolve_status = status

                self.assertEqual(self.flush_twice(), "")

                self.assertEqual(self.resolve_posts(), 2)
                self.assertEqual(sync_status(self.connection)["outbox_pending"], 1)

    def test_an_outbox_created_before_failed_rows_existed_gains_the_column(self) -> None:
        for column in ("failed_at", "first_refused_at", "resent_at", "contradicted_at", "sending_at"):
            self.connection.execute(f"ALTER TABLE workbench_outbox DROP COLUMN {column}")
        queue_ask_resolved(self.connection, "BR-6", 1, "approved", "111")

        ensure_sync_schema(self.connection)
        ensure_sync_schema(self.connection)

        self.assertEqual(flush_outbox(self.connection, self.client), 1)

    def test_an_event_queued_before_this_change_is_still_sent(self) -> None:
        old = {"ask_id": "BR-3", "resolution": "approved", "resolved_by": "kevin", "resolved_at": "2026-12-19T06:00:00Z"}
        self.connection.execute("INSERT INTO workbench_outbox (kind, payload, created_at) VALUES "
                                "('ask_resolved', ?, '2026-12-19T06:00:00Z')", (json.dumps(old),))

        self.assertEqual(flush_outbox(self.connection, self.client), 1)

        self.assertEqual(self.workbench.resolutions, [("BR-3", {"version": 1, "outcome": "approved"})])


class UnshownDecisionTest(SyncTestCase):
    def test_a_decision_queued_without_the_question_shown_is_never_sent(self) -> None:
        self.connection.execute(
            "INSERT INTO workbench_outbox (kind, payload, created_at) VALUES (?, ?, ?)",
            (sync.ASK_RESOLVED, json.dumps({"ask_id": "BR-3", "version": 1, "outcome": "approved",
                                            "boardroom_ask_id": 1}), "2026-12-01T00:00:00Z"),
        )
        sync.ensure_sync_schema(self.connection)
        sync.sync_once(self.connection, self.client)
        self.assertEqual(self.workbench.resolutions, [])
        self.assertEqual(sync.refused_resolution(self.connection, 1)["error"], sync.UNSHOWN_ERROR)


class ResendTest(SyncTestCase):
    def setUp(self) -> None:
        super().setUp()
        queue_ask_resolved(self.connection, "BR-7", 2, "approved", "111", "kevin", 1)
        self.workbench.open_asks = [{"id": "BR-7", "body": {"version": 2}}]

    def flush(self) -> int:
        with contextlib.redirect_stderr(io.StringIO()):
            return flush_outbox(self.connection, self.client)

    def refuse_first_send(self, status: int = 409) -> None:
        self.workbench.resolve_status = status
        self.assertEqual(self.flush(), 0)
        self.workbench.resolve_status = None

    def posts(self) -> int:
        return sum(1 for method, _, _ in self.workbench.requests if method == "POST")

    def delivery_state(self) -> str | None:
        delivery = refused_resolution(self.connection, 1)
        return None if delivery is None else delivery["state"]

    def assert_stands(self, posts: int = 1) -> None:
        self.assertEqual(self.flush(), 0)
        self.assertEqual(self.flush(), 0)
        self.assertEqual(self.posts(), posts)
        self.assertEqual(self.delivery_state(), "refused")
        self.assertEqual(sync_status(self.connection)["outbox_failed"], 1)

    def test_an_unchanged_open_ask_gets_the_identical_answer_once_more(self) -> None:
        for status in (404, 409):
            with self.subTest(status=status):
                self.connection.execute("UPDATE workbench_outbox SET sent_at = NULL, first_refused_at = NULL, "
                                        "resent_at = NULL")
                self.workbench.resolutions.clear()
                self.refuse_first_send(status)
                self.assertEqual(self.delivery_state(), "resend_pending")

                self.assertEqual(self.flush(), 1)
                self.assertEqual(self.flush(), 0)

                self.assertEqual(self.workbench.resolutions, [
                    ("BR-7", {"version": 2, "outcome": "approved", "approver": "111", "telegram_user_id": "111"})])
                self.assertIsNone(self.delivery_state())

    def test_an_ask_no_longer_open_at_that_version_is_not_resent(self) -> None:
        cases = {
            "superseded, withdrawn, expired or answered": [],
            "another version": [{"id": "BR-7", "body": {"version": 3}}],
            "replaced by a new ask": [{"id": "BR-9", "body": {"version": 2}}],
        }
        for name, open_asks in cases.items():
            with self.subTest(name):
                self.connection.execute("UPDATE workbench_outbox SET first_refused_at = NULL, failed_at = NULL")
                self.workbench.requests.clear()
                self.refuse_first_send()
                self.workbench.open_asks = open_asks
                self.assert_stands()

    def test_a_later_different_answer_to_the_same_ask_stops_the_resend(self) -> None:
        self.refuse_first_send()
        queue_ask_resolved(self.connection, "BR-7", 2, "rejected", "111", "kevin", 2)
        self.workbench.resolve_status = 403

        self.assertEqual(self.flush(), 0)

        self.assertEqual(self.posts(), 2)
        self.assertEqual(self.delivery_state(), "refused")

    def test_a_second_refusal_stands(self) -> None:
        self.refuse_first_send()
        self.workbench.resolve_status = 409
        self.assert_stands(posts=2)

    def test_a_resend_that_fails_in_transit_is_not_tried_again(self) -> None:
        self.refuse_first_send()
        self.workbench.resolve_status = 503
        self.assert_stands(posts=2)

    def test_a_resend_interrupted_before_its_result_was_saved_is_not_repeated(self) -> None:
        self.refuse_first_send()
        self.connection.execute("UPDATE workbench_outbox SET resent_at = '2026-12-28T00:00:00Z'")
        self.assert_stands()

    def test_overlapping_syncs_resend_only_once(self) -> None:
        self.refuse_first_send()
        both_read_the_list = threading.Barrier(2, timeout=5)
        lock = threading.Lock()
        client = self.client

        class SlowList:
            def open_asks(self) -> list[dict[str, Any]]:
                listed = client.open_asks()
                both_read_the_list.wait()
                return listed

            def resolve_ask(self, ask_id: str, version: int, outcome: str, approver: str | None) -> None:
                client.resolve_ask(ask_id, version, outcome, approver)

        with contextlib.redirect_stderr(io.StringIO()):
            workers = [
                threading.Thread(target=flush_outbox, args=(self.connection, SlowList(), lock)) for _ in range(2)
            ]
            for worker in workers:
                worker.start()
            for worker in workers:
                worker.join()

        self.assertEqual(self.posts(), 2)
        self.assertIsNone(self.delivery_state())

    def test_refusals_a_resend_cannot_fix_are_never_resent(self) -> None:
        for status in (400, 403):
            with self.subTest(status=status):
                self.connection.execute("UPDATE workbench_outbox SET failed_at = NULL")
                self.workbench.requests.clear()
                self.refuse_first_send(status)
                self.assert_stands()

    def test_an_unreadable_open_list_waits_and_a_refused_one_stands(self) -> None:
        self.refuse_first_send()
        self.workbench.open_asks_status = 503
        self.assertEqual(self.flush(), 0)
        self.assertEqual(self.delivery_state(), "resend_pending")
        self.workbench.open_asks_status = 403
        self.assert_stands()


class ContradictedAnswerTest(SyncTestCase):
    def setUp(self) -> None:
        super().setUp()
        self.directory = tempfile.TemporaryDirectory()
        self.database = str(Path(self.directory.name) / "boardroom.db")
        self.open_database()

    def tearDown(self) -> None:
        super().tearDown()
        self.directory.cleanup()

    def open_database(self) -> None:
        self.connection.close()
        self.connection = open_store(self.database)
        ensure_sync_schema(self.connection)
        asks.ensure_ask_schema(self.connection)

    def shown_ask(self, message_id: int) -> int:
        fields = {"question": "Ship it?", "workbench_ask_id": "BR-7", "workbench_ask_version": 2}
        ask_id = asks.create_ask(self.connection, fields, "bullpen")["id"]
        asks.mark_posted(self.connection, ask_id, "chat", 1, message_id, "Ship it?")
        return ask_id

    def press(self, ask_id: int, action: str, message_id: int) -> None:
        with self.connection:
            asks.press(self.connection, ask_id, action, "111", "111", "kevin", ("chat", message_id))

    def flush(self, status: int | None = None) -> None:
        self.workbench.resolve_status = status
        with contextlib.redirect_stderr(io.StringIO()):
            flush_outbox(self.connection, self.client)
        self.workbench.resolve_status = None

    def posts(self) -> int:
        return sum(1 for method, _, _ in self.workbench.requests if method == "POST")

    def sent_outcomes(self) -> list[str]:
        return [body["outcome"] for _, body in self.workbench.resolutions]

    def test_an_unsent_answer_is_held_back_after_the_other_button_on_the_same_message(self) -> None:
        cases = [(first, other, failure, pressed_on)
                 for first, other in (("approve", "reject"), ("reject", "approve"))
                 for failure in (None, 401, 408, 429, 503, 404, 409)
                 for pressed_on in (1, 99)]
        for first, other, failure, pressed_on in cases:
            with self.subTest(first=first, failure=failure, pressed_on=pressed_on):
                self.connection.execute("DELETE FROM workbench_outbox")
                self.workbench.requests.clear()
                self.workbench.open_asks = [{"id": "BR-7", "body": {"version": 2}}]
                ask_id = self.shown_ask(1)
                self.press(ask_id, first, 1)
                if failure:
                    self.flush(failure)
                attempted = self.posts()
                self.press(ask_id, other, pressed_on)
                self.open_database()

                self.flush()
                self.flush()

                self.assertEqual(self.posts(), attempted)
                self.assertEqual(refused_resolution(self.connection, ask_id)["state"], "refused")
                self.assertEqual(sync_status(self.connection)["outbox_pending"], 0)

    def test_only_the_latest_answer_is_sent_when_two_messages_disagree(self) -> None:
        for first, other, expected in (("approve", "reject", "rejected"), ("reject", "approve", "approved")):
            with self.subTest(first=first):
                self.connection.execute("DELETE FROM workbench_outbox")
                self.workbench.resolutions.clear()
                earlier, later = self.shown_ask(1), self.shown_ask(2)
                self.press(earlier, first, 1)
                self.flush(503)
                self.press(later, other, 2)
                self.open_database()

                self.flush()

                self.assertEqual(self.sent_outcomes(), [expected])
                self.assertEqual(refused_resolution(self.connection, earlier)["error"], sync.CONTRADICTED_ERROR)

    def test_an_answer_that_did_go_out_is_not_left_marked_as_failed(self) -> None:
        self.press(self.shown_ask(1), "approve", 1)
        connection = self.connection

        class MarkedFailedMeanwhile:
            def resolve_ask(self, *args: Any) -> None:
                connection.execute("UPDATE workbench_outbox SET failed_at = 'other process'")

        flush_outbox(connection, MarkedFailedMeanwhile())

        self.assertEqual(sync_status(connection)["outbox_failed"], 0)


class OverlappingProcessTest(SyncTestCase):
    def setUp(self) -> None:
        super().setUp()
        self.directory = tempfile.TemporaryDirectory()
        database = str(Path(self.directory.name) / "boardroom.db")
        self.connection.close()
        self.connection = open_store(database)
        ensure_sync_schema(self.connection)
        self.other = open_store(database)
        ensure_sync_schema(self.other)
        with self.connection:
            queue_ask_resolved(self.connection, "BR-7", 2, "approved", "111")

    def tearDown(self) -> None:
        self.other.close()
        super().tearDown()
        self.directory.cleanup()

    def posts(self) -> int:
        return sum(1 for method, _, _ in self.workbench.requests if method == "POST")

    def flush(self, connection: Any, source: Any) -> None:
        with contextlib.redirect_stderr(io.StringIO()):
            flush_outbox(connection, source)

    def client_that_first_runs(self, meanwhile: Any) -> Any:
        client = self.client

        class Interrupted:
            def open_asks(self) -> list[dict[str, Any]]:
                meanwhile()
                return client.open_asks()

            def resolve_ask(self, ask_id: str, *args: Any) -> None:
                if ask_id == "OTHER":
                    meanwhile()
                client.resolve_ask(ask_id, *args)

        return Interrupted()

    def test_an_answer_another_process_is_sending_is_not_posted_again(self) -> None:
        client, posted_by_other = self.client, []
        other, flush = self.other, self.flush

        class Overlapped:
            def resolve_ask(self, *args: Any) -> None:
                flush(other, client)
                posted_by_other.extend(client_posts())
                client.resolve_ask(*args)

        def client_posts() -> list[str]:
            return [path for method, path, _ in self.workbench.requests if method == "POST"]

        self.flush(self.connection, Overlapped())

        self.assertEqual(posted_by_other, [])
        self.assertEqual(self.posts(), 1)

    def test_a_queue_read_before_another_process_sent_is_not_posted_again(self) -> None:
        for status in (None, 403, 404):
            with self.subTest(status=status):
                self.connection.execute("DELETE FROM workbench_outbox")
                with self.connection:
                    queue_ask_resolved(self.connection, "OTHER", 1, "approved", "111")
                    queue_ask_resolved(self.connection, "BR-7", 2, "approved", "111")
                self.workbench.requests.clear()
                self.workbench.resolve_status = status

                def other_process_runs() -> None:
                    with self.other:
                        self.other.execute("UPDATE workbench_outbox SET sent_at = 'x' WHERE id = "
                                           "(SELECT MIN(id) FROM workbench_outbox)")
                    self.flush(self.other, self.client)

                self.flush(self.connection, self.client_that_first_runs(other_process_runs))

                self.assertEqual(sum("BR-7" in path for _, path, _ in self.workbench.requests), 1)

    def test_a_claim_left_by_a_stopped_process_is_sent_later(self) -> None:
        for claimed_at, posted in ((sync.utc_now(), 0), ("2026-01-01T00:00:00Z", 1)):
            with self.subTest(claimed_at=claimed_at):
                with self.connection:
                    self.connection.execute("UPDATE workbench_outbox SET sending_at = ?", (claimed_at,))

                self.flush(self.connection, self.client)

                self.assertEqual(self.posts(), posted)

    def test_a_late_refusal_does_not_mark_a_sent_answer_failed(self) -> None:
        self.workbench.resolve_status = 409
        self.flush(self.connection, self.client)
        self.workbench.resolve_status = None

        def other_process_resends() -> None:
            self.flush(self.other, self.client)
            self.workbench.open_asks = []

        self.workbench.open_asks = [{"id": "BR-7", "body": {"version": 2}}]
        self.flush(self.connection, self.client_that_first_runs(other_process_resends))

        self.assertEqual(sync_status(self.connection)["outbox_failed"], 0)
        self.assertEqual(self.posts(), 2)


class ScheduledSyncTest(unittest.TestCase):
    """Acceptance: a changed Workbench task appears in Boardroom within one schedule interval."""

    interval = 0.5

    def setUp(self) -> None:
        self.workbench = FakeWorkbench()
        self.directory = tempfile.TemporaryDirectory()
        token_file = Path(self.directory.name) / "token"
        token_file.write_text(TOKEN + "\n", encoding="utf-8")
        environ = {
            "WORKBENCH_URL": self.workbench.url,
            "WORKBENCH_TOKEN_FILE": str(token_file),
            "BOARDROOM_SYNC_INTERVAL": str(self.interval),
        }
        self.server = build_server(":memory:", 0, environ)
        self.port = self.server.server_address[1]
        self.reader = tokens.mint(self.server.connection, "reader", [tokens.WRITE])["token"]
        threading.Thread(target=self.server.serve_forever, daemon=True).start()

    def tearDown(self) -> None:
        self.server.shutdown()
        self.server.server_close()
        self.workbench.close()
        self.directory.cleanup()

    def task_in_boardroom(self, task_id: str) -> dict[str, Any] | None:
        scheduler = self.server.sync_scheduler
        with scheduler.lock:
            return record(scheduler.connection, "tasks", task_id)

    def wait_for(self, check: Any, limit: float) -> float:
        started = time.monotonic()
        while time.monotonic() - started < limit:
            if check():
                return time.monotonic() - started
            time.sleep(0.01)
        self.fail(f"condition not met within {limit}s")

    def test_changed_task_appears_within_one_interval(self) -> None:
        self.workbench.put_task("BENCH-9", T0, status="ready")
        self.server.sync_scheduler.start()
        self.wait_for(lambda: self.task_in_boardroom("BENCH-9") is not None, self.interval)

        self.workbench.put_task("BENCH-9", T0 + 60, status="done")
        elapsed = self.wait_for(lambda: (self.task_in_boardroom("BENCH-9") or {}).get("status") == "done",
                                self.interval * 2)
        self.assertLess(elapsed, self.interval + 0.2)

        self.wait_for(lambda: self.status()["last_run"]["status"] == "ok", self.interval * 2)
        status = self.status()
        self.assertEqual(status["feed"]["cursor"], self.workbench.issued[-1])
        self.assertEqual(status["outbox_pending"], 0)

    def test_synced_tasks_are_listed_newest_first(self) -> None:
        self.workbench.put_task("BENCH-1", T0, title="old")
        self.workbench.put_task("BENCH-2", T0 + 86400, title="new")
        self.server.sync_scheduler.start()
        self.wait_for(lambda: self.task_in_boardroom("BENCH-2") is not None, self.interval)

        status, body = self.request("/workbench/tasks?limit=5", token=self.reader)
        self.assertEqual(status, 200)
        self.assertEqual([task["id"] for task in body["tasks"]], ["BENCH-2", "BENCH-1"])
        self.assertEqual(self.request("/workbench/tasks", token=None)[0], 401)
        self.assertEqual(self.request("/workbench/secrets", token=self.reader)[0], 404)

    def status(self) -> dict[str, Any]:
        status, body = self.request("/sync/status", token=self.reader)
        self.assertEqual(status, 200)
        return body

    def request(self, path: str, data: bytes | None = None, token: str | None = None) -> tuple[int, Any]:
        headers = {"Content-Type": "application/json"}
        if token is not None:
            headers["Authorization"] = f"Bearer {token}"
        request = urllib.request.Request(f"http://127.0.0.1:{self.port}{path}", data=data, headers=headers)
        try:
            with urllib.request.urlopen(request, timeout=5) as response:
                return response.status, json.loads(response.read())
        except urllib.error.HTTPError as error:
            return error.code, json.loads(error.read())


class LockTest(SyncTestCase):
    def test_workbench_requests_run_without_holding_the_database_lock(self) -> None:
        lock = threading.Lock()
        held_during_fetch: list[bool] = []
        client = self.client

        class Probe:
            def changes(self, *args: Any) -> dict[str, Any]:
                held_during_fetch.append(lock.locked())
                return client.changes(*args)

            def resolve_ask(self, *args: Any) -> None:
                held_during_fetch.append(lock.locked())
                client.resolve_ask(*args)

        self.workbench.put_task("BENCH-1", T0)
        queue_ask_resolved(self.connection, "BR-1", 1, "approved", "111")

        result = sync_once(self.connection, Probe(), lock)

        self.assertEqual(result["status"], "ok")
        self.assertEqual(len(held_during_fetch), 2)
        self.assertFalse(any(held_during_fetch))


class ReplayedPages:
    """A Workbench that replays pages regardless of the cursor, as after a restore or from a lagging copy."""

    def __init__(self, *pages: dict[str, Any]) -> None:
        self.pages = list(pages)
        self.requests = 0

    def changes(self, cursor: str | None, limit: int) -> dict[str, Any]:
        self.requests += 1
        page = self.pages[min(self.requests, len(self.pages)) - 1]
        return {"tasks": [], "events": [], "runs": [], "more": False, **page}

    def resolve_ask(self, *args: Any) -> None:
        raise AssertionError("not used")


class ReplayTest(unittest.TestCase):
    def setUp(self) -> None:
        self.connection = open_store(":memory:")
        ensure_sync_schema(self.connection)

    def tearDown(self) -> None:
        self.connection.close()

    def test_an_older_version_replayed_after_a_newer_one_does_not_overwrite_it(self) -> None:
        source = ReplayedPages(
            {"tasks": [{"id": "T-1", "updated_at": T0 + 60, "status": "done"}], "cursor": "c1"},
            {"tasks": [{"id": "T-1", "updated_at": T0, "status": "ready"},
                       {"id": "T-2", "updated_at": T0 + 120, "status": "ready"}], "cursor": "c2"},
        )
        pull_feed(self.connection, source)

        self.assertEqual(pull_feed(self.connection, source)["tasks"], 2)

        self.assertEqual(record(self.connection, "tasks", "T-1")["status"], "done")
        self.assertEqual(record(self.connection, "tasks", "T-2")["status"], "ready")
        self.assertEqual(feed_cursor(self.connection), "c2")

    def test_a_page_that_says_more_but_returns_the_same_cursor_stops(self) -> None:
        source = ReplayedPages({"tasks": [{"id": "T-1", "updated_at": T0}], "cursor": "c1", "more": True})

        pull_feed(self.connection, source)

        self.assertEqual(source.requests, 2)


class IdOrderTest(unittest.TestCase):
    """BOARDROOM-12: listing orders integer ids by number and text ids as text."""

    def setUp(self) -> None:
        self.connection = open_store(":memory:")
        ensure_sync_schema(self.connection)

    def tearDown(self) -> None:
        self.connection.close()

    def listed(self, ids: list[Any], limit: int) -> list[str]:
        tasks = [{"id": record_id, "updated_at": T0} for record_id in ids]
        pull_feed(self.connection, ReplayedPages({"tasks": tasks, "cursor": "c"}))
        return [str(item["id"]) for item in list_records(self.connection, "tasks", limit)]

    def test_integer_ids_at_one_updated_at_are_listed_by_number(self) -> None:
        self.assertEqual(self.listed([2, 9, 10, 15], 10), ["15", "10", "9", "2"])

    def test_the_limit_keeps_the_numerically_newest_ids(self) -> None:
        self.assertEqual(self.listed([2, 9, 10, 15], 2), ["15", "10"])

    def test_text_ids_at_one_updated_at_keep_text_order_when_listed(self) -> None:
        self.assertEqual(self.listed(["BENCH-220", "BENCH-30"], 10), ["BENCH-30", "BENCH-220"])

    def test_sqlite_orders_ids_in_workbench_order(self) -> None:
        self.listed(["2", "15", "BENCH-30", "9", "BENCH-220", "10"], 10)
        rows = self.connection.execute("SELECT id FROM workbench_records ORDER BY id COLLATE workbench_id").fetchall()
        self.assertEqual([row[0] for row in rows], ["2", "9", "10", "15", "BENCH-220", "BENCH-30"])


class ConfigurationTest(unittest.TestCase):
    def test_no_url_means_no_sync(self) -> None:
        self.assertIsNone(client_from_environment({}))
        server = build_server(":memory:", 0, {})
        self.assertIsNone(server.sync_scheduler)
        server.server_close()

    def test_interval_must_be_positive(self) -> None:
        with self.assertRaises(ValueError):
            build_server(":memory:", 0, {"WORKBENCH_URL": "http://workbench.example", "BOARDROOM_SYNC_INTERVAL": "0"})

    def test_a_cut_off_reply_is_a_workbench_error(self) -> None:
        cut = http.client.IncompleteRead(b"{")
        with mock.patch("urllib.request.urlopen", side_effect=cut), self.assertRaises(WorkbenchError):
            WorkbenchClient("http://workbench.example").open_asks()

    def test_client_repr_hides_the_token(self) -> None:
        self.assertNotIn(TOKEN, repr(WorkbenchClient("http://workbench.example", TOKEN)))


if __name__ == "__main__":
    unittest.main()
