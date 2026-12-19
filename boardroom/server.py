"""HTTP service for Boardroom: health routes, decision log and OKRs. Standard library only."""

import json
import os
import re
import sqlite3
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any, Callable

from boardroom import store, tokens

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
            elif path == "/whoami":
                self.respond(OK, lambda: self.authorize(None))
            elif path == "/decisions":
                self.respond(OK, lambda: self.read(lambda: {"decisions": locked(store.list_decisions)}))
            elif path == "/okrs":
                self.respond(OK, lambda: self.read(lambda: {"okrs": locked(store.list_okrs)}))
            elif values:
                okr_id = int(values.group(1))
                self.respond(OK, lambda: self.read(lambda: {"values": locked(store.list_okr_values, okr_id)}))
            else:
                self.send_json(NOT_FOUND, {"error": "not_found"})

        def do_POST(self) -> None:
            path = self.path.split("?", 1)[0]
            values = OKR_VALUES_PATH.match(path)
            if path == "/decisions":
                self.respond(CREATED, lambda: self.write(store.create_decision))
            elif path == "/okrs":
                self.respond(CREATED, lambda: self.write(store.create_okr))
            elif values:
                okr_id = int(values.group(1))
                self.respond(OK, lambda: self.write(lambda db, body, who: store.record_okr_value(db, okr_id, body, who)))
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

        def write(self, action: Callable[[sqlite3.Connection, Any, str], Any]) -> Any:
            caller = self.authorize(tokens.WRITE)
            return locked(action, self.read_json(), caller["participant"])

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
            if status == UNAUTHORIZED:
                self.send_header("WWW-Authenticate", 'Bearer realm="boardroom"')
            self.end_headers()
            self.wfile.write(payload)

        def log_message(self, format: str, *args: object) -> None:
            return

    return Handler


def build_server(database: str, port: int) -> ThreadingHTTPServer:
    store.ensure_parent(database)
    connection = store.open_store(database)
    server = ThreadingHTTPServer(("0.0.0.0", port), make_handler(connection))
    server.connection = connection  # type: ignore[attr-defined]
    return server


def main() -> None:
    database = os.environ[DATABASE_ENV]
    port = int(os.environ.get(PORT_ENV, DEFAULT_PORT))
    build_server(database, port).serve_forever()


if __name__ == "__main__":
    main()
