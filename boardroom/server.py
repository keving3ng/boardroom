"""HTTP service for Boardroom: health routes, decision log, OKRs and their chart page, Workbench sync, OKR collectors and Asks via the Boardroom Telegram bot. Standard library only."""

from __future__ import annotations

import json
import os
import re
import sqlite3
import sys
import threading
import urllib.parse
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any, Callable

from boardroom import answer_alerts, asks, charts, collectors, loop_alerts, model_settings, process_review, stats_origin, store, sync, telegram, tokens, workbench

DATABASE_ENV = store.DATABASE_ENV
PORT_ENV = "BOARDROOM_PORT"
DEFAULT_PORT = 8000
MAX_BODY = 64 * 1024
OK = 200
CREATED = 201
BAD_REQUEST = 400
UNAUTHORIZED = 401
FORBIDDEN = 403
NOT_FOUND = 404
CONFLICT = 409
TOO_LARGE = 413
UNAVAILABLE = 503
OKR_VALUES_PATH = re.compile(r"^/okrs/(\d{1,18})/values$")
WORKBENCH_PATH = re.compile(r"^/workbench/([a-z_]+)$")
METRIC_PATH = re.compile(r"^/metrics/([a-z][a-z0-9_]{0,63})$")
ASK_PATH = re.compile(r"^/asks/(\d{1,18})$")
ASK_RESOLVE_PATH = re.compile(r"^/asks/(\d{1,18})/resolve$")
PAGE_POLICY = (
    "default-src 'none'; script-src 'self'; style-src 'self'; connect-src 'self'; img-src 'self'; "
    "base-uri 'none'; form-action 'none'; frame-ancestors 'none'"
)
MODELS_PAGE = "/models"
QUESTION_NOT_SHOWN = (
    "not recorded: the Telegram bot is off or has not shown this ask's Workbench question yet; see post_error"
)
DEFAULT_LIST_LIMIT = 100
MAX_LIST_LIMIT = 1000


class BadRequest(Exception):
    def __init__(self, status: int, error: str) -> None:
        super().__init__(error)
        self.status = status
        self.error = error


def decide_ask(
    connection: sqlite3.Connection, ask_id: int, body: Any, participant: str, bot: telegram.Bot | None
) -> dict[str, Any]:
    """The owner's web decision. An answer that did not take effect is a 409, never a success."""
    approver_id, name = (bot.approver_id, bot.approver_name) if bot else (None, participant)
    with connection:
        result = asks.decide_from_web(connection, ask_id, body, approver_id, name)
    ask = result["ask"]
    if result["outcome"] == "not_shown":
        raise BadRequest(CONFLICT, QUESTION_NOT_SHOWN)
    if ask["status"] != body["resolution"]:
        raise BadRequest(CONFLICT, f"already {ask['status']} by {ask['resolved_by']} at {ask['resolved_at']}")
    return {"outcome": result["outcome"], "ask": asks.public_view(ask)}


def make_handler(
    connection: sqlite3.Connection, lock: threading.Lock | None = None, bot: telegram.Bot | None = None
) -> type[BaseHTTPRequestHandler]:
    lock = lock or threading.Lock()

    def locked(action: Callable[..., Any], *args: Any) -> Any:
        with lock:
            return action(connection, *args)

    class Handler(BaseHTTPRequestHandler):
        def do_GET(self) -> None:
            path, _, query = self.path.partition("?")
            values = OKR_VALUES_PATH.match(path)
            synced = WORKBENCH_PATH.match(path)
            metric = METRIC_PATH.match(path)
            ask = ASK_PATH.match(path)
            page = charts.static_file(path)
            if page is not None:
                self.send_page(*page, self.page_policy(path))
            elif path in ("/okr/", "/models/"):
                self.send_redirect(path.rstrip("/"))
            elif path == "/okr/data":
                self.respond(OK, lambda: self.read(lambda: locked(charts.okr_charts)))
            elif path == "/healthz":
                self.send_json(OK, {"status": "ok"})
            elif path == "/readyz":
                ready = locked(store.database_is_ready)
                self.send_json(OK if ready else UNAVAILABLE, {"status": "ready" if ready else "not_ready"})
            elif path == "/whoami":
                self.respond(OK, lambda: self.authorize(None))
            elif path == "/decisions":
                self.respond(OK, lambda: self.read(lambda: {"decisions": locked(store.list_decisions)}))
            elif path == "/okrs":
                self.respond(OK, lambda: self.read(lambda: {"okrs": locked(store.list_okrs)}))
            elif values:
                okr_id = int(values.group(1))
                self.respond(OK, lambda: self.read(lambda: {"values": locked(store.list_okr_values, okr_id)}))
            elif path == "/sync/status":
                self.respond(OK, lambda: self.read(lambda: locked(sync.sync_status)))
            elif synced and synced.group(1) in workbench.RESOURCES:
                resource = synced.group(1)
                limit = list_limit(query)
                self.respond(OK, lambda: self.read(lambda: {resource: locked(sync.list_records, resource, limit)}))
            elif path == "/collectors/status":
                self.respond(OK, lambda: self.read(lambda: locked(collectors.collector_status)))
            elif path == "/alerts":
                open_only = urllib.parse.parse_qs(query).get("open", ["0"])[-1] in ("1", "true")
                self.respond(OK, lambda: self.read(lambda: {"alerts": locked(collectors.list_alerts, open_only)}))
            elif path == "/metrics":
                self.respond(OK, lambda: self.read(lambda: {"metrics": locked(collectors.list_metrics)}))
            elif metric:
                name = metric.group(1)
                self.respond(OK, lambda: self.read(lambda: {"metric": name, "values": locked(
                    collectors.list_metric_values, name)}))
            elif path == "/asks":
                status = urllib.parse.parse_qs(query).get("status", [None])[-1]
                self.respond(OK, lambda: self.read(
                    lambda: {"asks": [asks.public_view(a) for a in locked(asks.list_asks, status)]}))
            elif ask:
                ask_id = int(ask.group(1))
                self.respond(OK, lambda: self.read_ask(ask_id))
            elif path == "/process/baselines":
                self.respond(OK, lambda: self.read(lambda: locked(process_review.baselines, charts.SERIES)))
            elif path == "/model-settings":
                self.respond(OK, lambda: locked(model_settings.current_settings))
            elif path == "/telegram/status":
                self.respond(OK, lambda: self.read(lambda: locked(telegram.telegram_status, bot)))
            else:
                self.send_json(NOT_FOUND, {"error": "not_found"})

        def do_POST(self) -> None:
            path = self.path.split("?", 1)[0]
            values = OKR_VALUES_PATH.match(path)
            ask = ASK_RESOLVE_PATH.match(path)
            if path == "/decisions":
                self.respond(CREATED, lambda: self.write(store.create_decision))
            elif path == "/okrs":
                self.respond(CREATED, lambda: self.write(store.create_okr))
            elif values:
                okr_id = int(values.group(1))
                self.respond(OK, lambda: self.write(lambda db, body, who: store.record_okr_value(db, okr_id, body, who)))
            elif path == "/asks":
                self.respond(CREATED, lambda: self.write(asks.create_ask))
            elif path == "/restarts":
                self.respond(OK, lambda: self.write(collectors.record_restart))
            elif path == "/process/audit-findings":
                self.respond(OK, lambda: self.write(process_review.ingest_findings))
            elif path == "/model-settings":
                self.respond(OK, lambda: self.write_as_owner(model_settings.change_model))
            elif path == "/model-settings/undo":
                self.respond(OK, lambda: self.write_as_owner(model_settings.undo_change))
            elif ask:
                ask_id = int(ask.group(1))
                self.respond(OK, lambda: self.write_as_owner(
                    lambda db, body, who: decide_ask(db, ask_id, body, who, bot), tokens.APPROVE,
                    "only the owner may decide asks"))
            else:
                self.send_json(NOT_FOUND, {"error": "not_found"})

        def authorize(self, capability: str | None) -> dict[str, Any]:
            """Accept only live Boardroom-minted tokens; tokens from any other issuer are unknown here."""
            scheme, _, token = self.headers.get("Authorization", "").partition(" ")
            caller = locked(tokens.authenticate, token.strip()) if scheme.lower() == "bearer" else None
            if caller is None:
                self.close_connection = True
                raise BadRequest(UNAUTHORIZED, "unauthorized")
            if capability is not None and capability not in caller["capabilities"]:
                self.close_connection = True
                raise BadRequest(FORBIDDEN, f"needs {capability}")
            return {"participant": caller["participant"], "capabilities": caller["capabilities"]}

        def read(self, action: Callable[[], Any]) -> Any:
            self.authorize(None)
            return action()

        def read_ask(self, ask_id: int) -> dict[str, Any]:
            """The owner, who may decide it here, also gets the Workbench question a linked ask stands for."""
            caller = self.authorize(None)
            ask = locked(asks.get_ask, ask_id)
            is_owner = caller["participant"] == model_settings.OWNER and tokens.APPROVE in caller["capabilities"]
            shown = asks.read_back(ask, caller["participant"], is_owner)
            if is_owner:
                shown["workbench_question"] = ask["workbench_shown"]
            return shown

        def write(self, action: Callable[[sqlite3.Connection, Any, str], Any], capability: str = tokens.WRITE) -> Any:
            caller = self.authorize(capability)
            return locked(action, self.read_json(), caller["participant"])

        def write_as_owner(
            self,
            action: Callable[[sqlite3.Connection, Any, str], Any],
            capability: str = tokens.MODELS,
            refusal: str = "only the owner may change model settings",
        ) -> Any:
            if self.authorize(capability)["participant"] != model_settings.OWNER:
                self.close_connection = True
                raise BadRequest(FORBIDDEN, refusal)
            return self.write(action, capability)

        def respond(self, status: int, action: Callable[[], Any]) -> None:
            try:
                self.send_json(status, action())
            except BadRequest as error:
                self.send_json(error.status, {"error": error.error})
            except store.InvalidInput as error:
                self.send_json(BAD_REQUEST, {"error": str(error)})
            except store.UnknownOkr:
                self.send_json(NOT_FOUND, {"error": "okr_not_found"})
            except (model_settings.StaleRevision, model_settings.NothingToUndo) as error:
                self.send_json(CONFLICT, {"error": str(error)})
            except asks.UnknownAsk:
                self.send_json(NOT_FOUND, {"error": "ask_not_found"})

        def read_json(self) -> Any:
            try:
                length = int(self.headers.get("Content-Length", "0"))
            except ValueError:
                raise BadRequest(BAD_REQUEST, "invalid Content-Length") from None
            if length < 0:
                raise BadRequest(BAD_REQUEST, "invalid Content-Length")
            if length > MAX_BODY:
                self.close_connection = True
                raise BadRequest(TOO_LARGE, "body too large")
            try:
                return json.loads(self.rfile.read(length) or b"null")
            except (ValueError, RecursionError):
                raise BadRequest(BAD_REQUEST, "body must be JSON") from None

        def send_json(self, status: int, body: Any) -> None:
            payload = json.dumps(body).encode("utf-8")
            self.send_response(status)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(payload)))
            if status == UNAUTHORIZED:
                self.send_header("WWW-Authenticate", 'Bearer realm="boardroom"')
            self.end_headers()
            self.wfile.write(payload)

        def page_policy(self, path: str) -> str:
            if path != MODELS_PAGE:
                return PAGE_POLICY
            return stats_origin.allow_stats_host(PAGE_POLICY, self.headers.get_all("Host", []))

        def send_page(self, payload: bytes, content_type: str, policy: str) -> None:
            """The page shells hold no data; their scripts read it from the API."""
            self.send_response(OK)
            self.send_header("Content-Type", content_type)
            self.send_header("Content-Length", str(len(payload)))
            self.send_header("Content-Security-Policy", policy)
            self.send_header("X-Content-Type-Options", "nosniff")
            self.send_header("Referrer-Policy", "no-referrer")
            self.send_header("Cache-Control", "no-cache")
            self.end_headers()
            self.wfile.write(payload)

        def send_redirect(self, location: str) -> None:
            self.send_response(302)
            self.send_header("Location", location)
            self.send_header("Content-Length", "0")
            self.end_headers()

        def log_message(self, format: str, *args: object) -> None:
            return

    return Handler


def list_limit(query: str) -> int:
    raw = urllib.parse.parse_qs(query).get("limit", [str(DEFAULT_LIST_LIMIT)])[-1]
    try:
        return max(1, min(int(raw), MAX_LIST_LIMIT))
    except ValueError:
        return DEFAULT_LIST_LIMIT


class BoardroomServer(ThreadingHTTPServer):
    connection: sqlite3.Connection
    sync_scheduler: sync.SyncScheduler | None = None
    collector_scheduler: collectors.CollectorScheduler | None = None
    telegram_bot: telegram.Bot | None = None

    def background(self) -> tuple[Any, ...]:
        return (self.sync_scheduler, self.collector_scheduler, self.telegram_bot)

    def start_schedulers(self) -> None:
        for scheduler in self.background():
            if scheduler is not None:
                scheduler.start()

    def server_close(self) -> None:
        for scheduler in self.background():
            if scheduler is not None:
                scheduler.stop(timeout=5)
        super().server_close()


def report_sync_error(error: Exception) -> None:
    print(f"workbench sync failed: {type(error).__name__}: {error}", file=sys.stderr)


def build_server(database: str, port: int, environ: dict[str, str] | None = None) -> BoardroomServer:
    environ = {} if environ is None else environ
    store.ensure_parent(database)
    connection = store.open_store(database)
    sync.ensure_sync_schema(connection)
    collectors.ensure_collector_schema(connection)
    process_review.ensure_process_schema(connection)
    asks.ensure_ask_schema(connection)
    model_settings.ensure_model_schema(connection)
    telegram.ensure_telegram_schema(connection)
    lock = threading.Lock()
    scheduler = None
    interval = None
    client = workbench.client_from_environment(environ)
    if client is not None:
        interval = float(environ.get(sync.INTERVAL_ENV, sync.DEFAULT_INTERVAL))
        scheduler = sync.SyncScheduler(connection, client, interval, lock, report_sync_error)
    jobs = collectors.jobs_from_environment(environ, workbench_on=client is not None)
    notify = collectors.webhook_notifier(environ)
    bot = telegram.bot_from_environment(environ, connection, lock, client, notify)
    collector_scheduler = collectors.CollectorScheduler(
        connection, lock, jobs, notify,
        other_checks=(answer_alerts.check_answers, *loop_alerts.checks(bot is not None, interval)))
    server = BoardroomServer(("0.0.0.0", port), make_handler(connection, lock, bot))
    server.connection = connection
    server.sync_scheduler = scheduler
    server.collector_scheduler = collector_scheduler
    server.telegram_bot = bot
    return server


def main() -> None:
    database = os.environ[DATABASE_ENV]
    port = int(os.environ.get(PORT_ENV, DEFAULT_PORT))
    server = build_server(database, port, dict(os.environ))
    server.start_schedulers()
    server.serve_forever()


if __name__ == "__main__":
    main()
