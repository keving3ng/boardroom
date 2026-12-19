"""HTTP service for Boardroom: health routes, decision log and OKRs. Standard library only."""

import json
import os
import re
import sqlite3
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any, Callable

from boardroom import store

DATABASE_ENV = "BOARDROOM_DATABASE"
PORT_ENV = "BOARDROOM_PORT"
DEFAULT_PORT = 8000
MAX_BODY = 64 * 1024
OK = 200
CREATED = 201
BAD_REQUEST = 400
NOT_FOUND = 404
TOO_LARGE = 413
UNAVAILABLE = 503
OKR_VALUES_PATH = re.compile(r"^/okrs/(\d+)/values$")


class BadRequest(Exception):
    def __init__(self, status: int, error: str) -> None:
        super().__init__(error)
        self.status = status
        self.error = error


def make_handler(connection: sqlite3.Connection) -> type[BaseHTTPRequestHandler]:
    lock = threading.Lock()

    def locked(action: Callable[..., Any], *args: Any) -> Any:
        with lock:
            return action(connection, *args)

    class Handler(BaseHTTPRequestHandler):
        def do_GET(self) -> None:
            path = self.path.split("?", 1)[0]
            values = OKR_VALUES_PATH.match(path)
            if path == "/healthz":
                self.send_json(OK, {"status": "ok"})
            elif path == "/readyz":
                ready = locked(store.database_is_ready)
                self.send_json(OK if ready else UNAVAILABLE, {"status": "ready" if ready else "not_ready"})
            elif path == "/decisions":
                self.send_json(OK, {"decisions": locked(store.list_decisions)})
            elif path == "/okrs":
                self.send_json(OK, {"okrs": locked(store.list_okrs)})
            elif values:
                self.respond(OK, lambda: {"values": locked(store.list_okr_values, int(values.group(1)))})
            else:
                self.send_json(NOT_FOUND, {"error": "not_found"})

        def do_POST(self) -> None:
            path = self.path.split("?", 1)[0]
            values = OKR_VALUES_PATH.match(path)
            if path == "/decisions":
                self.respond(CREATED, lambda: locked(store.create_decision, self.read_json()))
            elif path == "/okrs":
                self.respond(CREATED, lambda: locked(store.create_okr, self.read_json()))
            elif values:
                self.respond(OK, lambda: locked(store.record_okr_value, int(values.group(1)), self.read_json()))
            else:
                self.send_json(NOT_FOUND, {"error": "not_found"})

        def respond(self, status: int, action: Callable[[], Any]) -> None:
            try:
                self.send_json(status, action())
            except BadRequest as error:
                self.send_json(error.status, {"error": error.error})
            except store.InvalidInput as error:
                self.send_json(BAD_REQUEST, {"error": str(error)})
            except store.UnknownOkr:
                self.send_json(NOT_FOUND, {"error": "okr_not_found"})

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
            except (UnicodeDecodeError, json.JSONDecodeError):
                raise BadRequest(BAD_REQUEST, "body must be JSON") from None

        def send_json(self, status: int, body: Any) -> None:
            payload = json.dumps(body).encode("utf-8")
            self.send_response(status)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(payload)))
            self.end_headers()
            self.wfile.write(payload)

        def log_message(self, format: str, *args: object) -> None:
            return

    return Handler


def build_server(database: str, port: int) -> ThreadingHTTPServer:
    store.ensure_parent(database)
    connection = store.open_store(database)
    return ThreadingHTTPServer(("0.0.0.0", port), make_handler(connection))


def main() -> None:
    database = os.environ[DATABASE_ENV]
    port = int(os.environ.get(PORT_ENV, DEFAULT_PORT))
    build_server(database, port).serve_forever()


if __name__ == "__main__":
    main()
