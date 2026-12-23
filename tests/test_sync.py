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

from boardroom import tokens
from boardroom.server import build_server
from boardroom.store import open_store
from boardroom.sync import (
    cursor_for,
    ensure_sync_schema,
    flush_outbox,
    list_records,
    pull_resource,
    queue_ask_resolved,
    record,
    sync_once,
)
from boardroom.workbench import RESOURCES, WorkbenchClient, WorkbenchError, client_from_environment

TOKEN = "test-token-not-a-secret"


class FakeWorkbench:
    """A Workbench sync API in memory: keyset pages ordered by (updated_at, id)."""

    def __init__(self) -> None:
        self.records: dict[str, dict[str, dict[str, Any]]] = {resource: {} for resource in RESOURCES}
        self.events: list[dict[str, Any]] = []
        self.requests: list[tuple[str, str, str | None]] = []
        self.fail_events = False
        self.lock = threading.Lock()
        fake = self

        class Handler(BaseHTTPRequestHandler):
            def do_GET(self) -> None:
                fake.requests.append(("GET", self.path, self.headers.get("Authorization")))
                parsed = urllib.parse.urlparse(self.path)
                resource = parsed.path.rsplit("/", 1)[-1]
                query = dict(urllib.parse.parse_qsl(parsed.query))
                with fake.lock:
                    rows = sorted(fake.records.get(resource, {}).values(), key=lambda r: (r.get("updated_at", ""), r["id"]))
                if "updated_after" in query:
                    after_id = query.get("after_id", "")
                    rows = [r for r in rows if "updated_at" not in r or fake.after(r, query["updated_after"], after_id)]
                self.reply(200, {"items": rows[: int(query["limit"])]})

            def do_POST(self) -> None:
                fake.requests.append(("POST", self.path, self.headers.get("Authorization")))
                body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
                if fake.fail_events:
                    self.reply(503, {"error": "unavailable"})
                    return
                fake.events.append(body)
                self.reply(202, {})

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

    @staticmethod
    def after(row: dict[str, Any], updated_after: str, after_id: str) -> bool:
        """Like a database keyset query: an integer id column compares as integers, a text one as text."""
        cursor_id: Any = int(after_id) if isinstance(row["id"], int) else after_id
        return (row["updated_at"], row["id"]) > (updated_after, cursor_id)

    def put(self, resource: str, record_id: Any, updated_at: str, **fields: Any) -> None:
        with self.lock:
            self.records[resource][str(record_id)] = {"id": record_id, "updated_at": updated_at, **fields}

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


class PullTest(SyncTestCase):
    def test_first_sync_stores_every_record_and_sets_the_cursor(self) -> None:
        self.workbench.put("tasks", "T-1", "2026-12-18T10:00:00Z", title="first")
        self.workbench.put("tasks", "T-2", "2026-12-18T11:00:00Z", title="second")

        self.assertEqual(pull_resource(self.connection, self.client, "tasks"), 2)

        self.assertEqual(record(self.connection, "tasks", "T-1")["title"], "first")
        self.assertEqual(cursor_for(self.connection, "tasks"), ("2026-12-18T11:00:00Z", "T-2"))

    def test_cursor_advances_and_only_changed_records_are_fetched(self) -> None:
        self.workbench.put("tasks", "T-1", "2026-12-18T10:00:00Z", status="ready")
        pull_resource(self.connection, self.client, "tasks")
        self.workbench.put("tasks", "T-1", "2026-12-19T09:00:00Z", status="done")

        self.assertEqual(pull_resource(self.connection, self.client, "tasks"), 1)

        self.assertEqual(record(self.connection, "tasks", "T-1")["status"], "done")
        self.assertEqual(cursor_for(self.connection, "tasks"), ("2026-12-19T09:00:00Z", "T-1"))
        last_get = [path for method, path, _ in self.workbench.requests if method == "GET"][-1]
        self.assertIn("updated_after=2026-12-18T10%3A00%3A00Z", last_get)
        self.assertIn("after_id=T-1", last_get)

    def test_nothing_new_leaves_the_cursor_where_it_was(self) -> None:
        self.workbench.put("usage", 1, "2026-12-18T10:00:00Z", tokens=10)
        pull_resource(self.connection, self.client, "usage")

        self.assertEqual(pull_resource(self.connection, self.client, "usage"), 0)
        self.assertEqual(cursor_for(self.connection, "usage"), ("2026-12-18T10:00:00Z", "1"))

    def test_records_sharing_an_updated_at_across_pages_are_not_skipped(self) -> None:
        for number in range(7):
            self.workbench.put("mcp_calls", f"c{number}", "2026-12-18T10:00:00Z", tool="search")

        self.assertEqual(pull_resource(self.connection, self.client, "mcp_calls", page_size=3), 7)

        stored = self.connection.execute(
            "SELECT COUNT(*) FROM workbench_records WHERE resource = 'mcp_calls'"
        ).fetchone()[0]
        self.assertEqual(stored, 7)

    def test_integer_ids_sharing_an_updated_at_across_a_digit_boundary_are_all_stored(self) -> None:
        """BOARDROOM-11: ids 1-9 then 10-15 at one updated_at; text order put "15" before "9"."""
        same_time = "2026-12-19T06:00:00Z"
        for number in range(1, 10):
            self.workbench.put("task_events", number, same_time)
        self.assertEqual(pull_resource(self.connection, self.client, "task_events"), 9)
        self.assertEqual(cursor_for(self.connection, "task_events"), (same_time, "9"))
        for number in range(10, 16):
            self.workbench.put("task_events", number, same_time)

        self.assertEqual(pull_resource(self.connection, self.client, "task_events"), 6)

        self.assertEqual(cursor_for(self.connection, "task_events"), (same_time, "15"))
        stored = self.connection.execute(
            "SELECT COUNT(*) FROM workbench_records WHERE resource = 'task_events'"
        ).fetchone()[0]
        self.assertEqual(stored, 15)
        self.assertEqual(pull_resource(self.connection, self.client, "task_events"), 0)

    def test_integer_ids_across_full_pages_pick_the_numerically_newest_id(self) -> None:
        """BOARDROOM-11: the newest of a full page 6-10 is 10, not "9", so no page is skipped."""
        for number in range(1, 16):
            self.workbench.put("task_events", number, "2026-12-19T06:00:00Z")

        self.assertEqual(pull_resource(self.connection, self.client, "task_events", page_size=5), 15)

        self.assertEqual(cursor_for(self.connection, "task_events"), ("2026-12-19T06:00:00Z", "15"))

    def test_text_ids_still_order_as_text(self) -> None:
        for name in ("BENCH-220", "BENCH-3", "BENCH-1000"):
            self.workbench.put("tasks", name, "2026-12-19T06:00:00Z")

        self.assertEqual(pull_resource(self.connection, self.client, "tasks", page_size=2), 3)

        self.assertEqual(cursor_for(self.connection, "tasks"), ("2026-12-19T06:00:00Z", "BENCH-3"))
        self.assertEqual(pull_resource(self.connection, self.client, "tasks", page_size=2), 0)

    def test_bad_page_stores_nothing_and_keeps_the_cursor(self) -> None:
        self.workbench.put("task_events", "e1", "2026-12-18T10:00:00Z")
        pull_resource(self.connection, self.client, "task_events")
        self.workbench.records["task_events"]["e2"] = {"id": "e2"}

        with self.assertRaises(WorkbenchError):
            pull_resource(self.connection, self.client, "task_events")
        self.assertEqual(cursor_for(self.connection, "task_events"), ("2026-12-18T10:00:00Z", "e1"))
        self.assertIsNone(record(self.connection, "task_events", "e2"))

    def test_sync_once_pulls_every_resource_and_sends_the_token(self) -> None:
        for resource in RESOURCES:
            self.workbench.put(resource, "x", "2026-12-18T10:00:00Z")

        result = sync_once(self.connection, self.client)

        self.assertEqual(result["status"], "ok")
        self.assertEqual(result["records"], {resource: 1 for resource in RESOURCES})
        self.assertTrue(all(auth == f"Bearer {TOKEN}" for _, _, auth in self.workbench.requests))

    def test_one_failing_resource_does_not_stop_the_others(self) -> None:
        self.workbench.records["usage"]["u"] = {"id": "u"}
        self.workbench.put("tasks", "T-1", "2026-12-18T10:00:00Z")

        result = sync_once(self.connection, self.client)

        self.assertEqual(result["status"], "error")
        self.assertIsNotNone(record(self.connection, "tasks", "T-1"))
        status = self.connection.execute("SELECT status FROM sync_runs ORDER BY id DESC").fetchone()[0]
        self.assertEqual(status, "error")


class AskResolvedTest(SyncTestCase):
    def test_resolved_ask_is_posted_once(self) -> None:
        queue_ask_resolved(self.connection, "ASK-1", "Ship it", "kevin")

        self.assertEqual(flush_outbox(self.connection, self.client), 1)
        self.assertEqual(flush_outbox(self.connection, self.client), 0)

        self.assertEqual(len(self.workbench.events), 1)
        event = self.workbench.events[0]
        self.assertEqual((event["type"], event["ask_id"], event["resolution"]), ("ask_resolved", "ASK-1", "Ship it"))

    def test_failed_post_is_retried_on_the_next_run(self) -> None:
        queue_ask_resolved(self.connection, "ASK-2", "No")
        self.workbench.fail_events = True

        self.assertEqual(flush_outbox(self.connection, self.client), 0)
        attempts, error = self.connection.execute("SELECT attempts, last_error FROM workbench_outbox").fetchone()
        self.assertEqual(attempts, 1)
        self.assertIn("503", error)
        self.assertNotIn(TOKEN, error)

        self.workbench.fail_events = False
        self.assertEqual(flush_outbox(self.connection, self.client), 1)
        self.assertEqual([event["ask_id"] for event in self.workbench.events], ["ASK-2"])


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
        self.writer = tokens.mint(self.server.connection, "chief-of-staff", [tokens.WRITE])["token"]
        self.approver = tokens.mint(self.server.connection, "bullpen", [tokens.WRITE, tokens.APPROVE])["token"]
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
        self.workbench.put("tasks", "T-9", "2026-12-18T10:00:00Z", status="ready")
        self.server.sync_scheduler.start()
        self.wait_for(lambda: self.task_in_boardroom("T-9") is not None, self.interval)

        self.workbench.put("tasks", "T-9", "2026-12-19T06:00:00Z", status="done")
        elapsed = self.wait_for(lambda: (self.task_in_boardroom("T-9") or {}).get("status") == "done", self.interval * 2)
        self.assertLess(elapsed, self.interval + 0.2)

        self.wait_for(lambda: self.status()["last_run"]["status"] == "ok", self.interval * 2)
        status = self.status()
        self.assertEqual(status["cursors"]["tasks"]["updated_at"], "2026-12-19T06:00:00Z")
        self.assertEqual(status["outbox_pending"], 0)

    def test_synced_tasks_are_listed_newest_first(self) -> None:
        self.workbench.put("tasks", "T-1", "2026-12-18T10:00:00Z", title="old")
        self.workbench.put("tasks", "T-2", "2026-12-19T10:00:00Z", title="new")
        self.server.sync_scheduler.start()
        self.wait_for(lambda: self.task_in_boardroom("T-2") is not None, self.interval)

        status, body = self.request("/workbench/tasks?limit=5", token=self.reader)
        self.assertEqual(status, 200)
        self.assertEqual([task["id"] for task in body["tasks"]], ["T-2", "T-1"])
        self.assertEqual(self.request("/workbench/tasks", token=None)[0], 401)
        self.assertEqual(self.request("/workbench/secrets", token=self.reader)[0], 404)

    def test_resolving_an_ask_needs_approve_and_reaches_workbench_on_the_next_run(self) -> None:
        body = json.dumps({"resolution": "Ship it"}).encode("utf-8")
        self.assertEqual(self.request("/asks/ASK-7/resolve", body, self.writer), (403, {"error": "needs boardroom_approve"}))
        self.assertEqual(self.request("/asks/ASK-7/resolve", b"{}", self.approver)[0], 400)

        status, queued = self.request("/asks/ASK-7/resolve", body, self.approver)
        self.assertEqual(status, 202)
        self.assertEqual(queued["resolved_by"], "bullpen")

        self.server.sync_scheduler.start()
        self.wait_for(lambda: len(self.workbench.events) == 1, self.interval * 2)
        event = self.workbench.events[0]
        self.assertEqual((event["type"], event["ask_id"], event["resolved_by"]), ("ask_resolved", "ASK-7", "bullpen"))
        self.wait_for(lambda: self.status()["outbox_pending"] == 0, self.interval)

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
            def changed(self, *args: Any) -> list[dict[str, Any]]:
                held_during_fetch.append(lock.locked())
                return client.changed(*args)

            def post_ask_resolved(self, payload: dict[str, Any]) -> None:
                held_during_fetch.append(lock.locked())
                client.post_ask_resolved(payload)

        self.workbench.put("tasks", "T-1", "2026-12-18T10:00:00Z")
        queue_ask_resolved(self.connection, "ASK-1", "Yes")

        result = sync_once(self.connection, Probe(), lock)

        self.assertEqual(result["status"], "ok")
        self.assertEqual(len(held_during_fetch), len(RESOURCES) + 1)
        self.assertFalse(any(held_during_fetch))


class ReplayedPages:
    """A Workbench that replays pages regardless of the cursor, as after a restore or from a lagging copy."""

    def __init__(self, *pages: list[dict[str, Any]]) -> None:
        self.pages = list(pages)
        self.requests = 0

    def changed(self, resource: str, updated_after: str | None, after_id: str | None, limit: int) -> list[dict[str, Any]]:
        self.requests += 1
        return self.pages[min(self.requests, len(self.pages)) - 1]

    def post_ask_resolved(self, payload: dict[str, Any]) -> None:
        raise AssertionError("not used")


class ReplayTest(unittest.TestCase):
    def setUp(self) -> None:
        self.connection = open_store(":memory:")
        ensure_sync_schema(self.connection)

    def tearDown(self) -> None:
        self.connection.close()

    def test_a_replayed_page_with_nothing_past_the_cursor_stores_nothing_and_stops(self) -> None:
        page = [{"id": "T-1", "updated_at": "2026-12-18T10:00:00Z"}, {"id": "T-2", "updated_at": "2026-12-18T11:00:00Z"}]
        source = ReplayedPages(page)

        self.assertEqual(pull_resource(self.connection, source, "tasks", page_size=2), 2)
        self.assertEqual(pull_resource(self.connection, source, "tasks", page_size=2), 0)

        self.assertEqual(source.requests, 3)

    def test_an_older_version_replayed_after_a_newer_one_does_not_overwrite_it(self) -> None:
        source = ReplayedPages(
            [{"id": "T-1", "updated_at": "2026-12-19T09:00:00Z", "status": "done"}],
            [{"id": "T-1", "updated_at": "2026-12-18T10:00:00Z", "status": "ready"},
             {"id": "T-2", "updated_at": "2026-12-20T08:00:00Z", "status": "ready"}],
        )
        pull_resource(self.connection, source, "tasks")

        self.assertEqual(pull_resource(self.connection, source, "tasks"), 2)

        self.assertEqual(record(self.connection, "tasks", "T-1")["status"], "done")
        self.assertEqual(record(self.connection, "tasks", "T-2")["status"], "ready")


SAME_TIME = "2026-12-19T06:00:00Z"


class KeysetPages:
    """A Workbench that pages by (updated_at, id), comparing ids by their own type: integers as numbers, text as text."""

    def __init__(self, ids: list[Any]) -> None:
        self.items = [{"id": record_id, "updated_at": SAME_TIME} for record_id in ids]

    def add(self, ids: list[Any]) -> None:
        self.items.extend({"id": record_id, "updated_at": SAME_TIME} for record_id in ids)

    def changed(self, resource: str, updated_after: str | None, after_id: str | None, limit: int) -> list[dict[str, Any]]:
        rows = sorted(self.items, key=lambda item: (item["updated_at"], item["id"]))
        if updated_after is not None and after_id is not None:
            rows = [item for item in rows if self.is_after(item, updated_after, after_id)]
        return rows[:limit]

    @staticmethod
    def is_after(item: dict[str, Any], updated_after: str, after_id: str) -> bool:
        cursor_id: Any = int(after_id) if isinstance(item["id"], int) else after_id
        return (item["updated_at"], item["id"]) > (updated_after, cursor_id)

    def post_ask_resolved(self, payload: dict[str, Any]) -> None:
        raise AssertionError("not used")


class IdOrderTest(unittest.TestCase):
    def setUp(self) -> None:
        self.connection = open_store(":memory:")
        ensure_sync_schema(self.connection)

    def tearDown(self) -> None:
        self.connection.close()

    def stored(self) -> int:
        return self.connection.execute("SELECT COUNT(*) FROM workbench_records").fetchone()[0]

    def test_boardroom_11_integer_ids_crossing_a_digit_boundary_at_one_updated_at_are_stored(self) -> None:
        source = KeysetPages(list(range(1, 10)))
        self.assertEqual(pull_resource(self.connection, source, "task_events"), 9)
        source.add(list(range(10, 16)))

        self.assertEqual(pull_resource(self.connection, source, "task_events"), 6)

        self.assertEqual(self.stored(), 15)
        self.assertEqual(cursor_for(self.connection, "task_events"), (SAME_TIME, "15"))

    def test_text_ids_at_one_updated_at_keep_text_order(self) -> None:
        source = KeysetPages(["BENCH-220"])
        pull_resource(self.connection, source, "tasks")
        source.add(["BENCH-30"])

        self.assertEqual(pull_resource(self.connection, source, "tasks"), 1)

        self.assertEqual(self.stored(), 2)
        self.assertEqual(cursor_for(self.connection, "tasks"), (SAME_TIME, "BENCH-30"))

    def listed_ids(self, ids: list[Any], resource: str, limit: int) -> list[str]:
        pull_resource(self.connection, KeysetPages(ids), resource)
        return [str(item["id"]) for item in list_records(self.connection, resource, limit)]

    def test_boardroom_12_integer_ids_at_one_updated_at_are_listed_by_number(self) -> None:
        self.assertEqual(self.listed_ids([2, 9, 10, 15], "task_events", 10), ["15", "10", "9", "2"])

    def test_boardroom_12_the_limit_keeps_the_numerically_newest_ids(self) -> None:
        self.assertEqual(self.listed_ids([2, 9, 10, 15], "task_events", 2), ["15", "10"])

    def test_boardroom_12_sqlite_orders_ids_in_workbench_order(self) -> None:
        pull_resource(self.connection, KeysetPages(["2", "15", "BENCH-30", "9", "BENCH-220", "10"]), "task_events")

        rows = self.connection.execute(
            "SELECT id FROM workbench_records ORDER BY id COLLATE workbench_id"
        ).fetchall()

        self.assertEqual([row[0] for row in rows], ["2", "9", "10", "15", "BENCH-220", "BENCH-30"])

    def test_listing_returns_at_most_limit_rows_when_the_resource_has_more(self) -> None:
        self.assertEqual(len(self.listed_ids(list(range(1, 30)), "task_events", 5)), 5)

    def test_text_ids_at_one_updated_at_keep_text_order_when_listed(self) -> None:
        self.assertEqual(self.listed_ids(["BENCH-220", "BENCH-30"], "tasks", 10), ["BENCH-30", "BENCH-220"])


class ConfigurationTest(unittest.TestCase):
    def test_no_url_means_no_sync(self) -> None:
        self.assertIsNone(client_from_environment({}))
        server = build_server(":memory:", 0, {})
        self.assertIsNone(server.sync_scheduler)
        server.server_close()

    def test_interval_must_be_positive(self) -> None:
        with self.assertRaises(ValueError):
            build_server(":memory:", 0, {"WORKBENCH_URL": "http://workbench.example", "BOARDROOM_SYNC_INTERVAL": "0"})

    def test_client_repr_hides_the_token(self) -> None:
        self.assertNotIn(TOKEN, repr(WorkbenchClient("http://workbench.example", TOKEN)))


if __name__ == "__main__":
    unittest.main()
