"""HTTP service for Boardroom: health routes only at this stage. Standard library only."""

import json
import os
import sqlite3
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

from boardroom.store import database_is_ready, ensure_parent, open_store

DATABASE_ENV = "BOARDROOM_DATABASE"
PORT_ENV = "BOARDROOM_PORT"
DEFAULT_PORT = 8000
NOT_FOUND = 404
OK = 200
UNAVAILABLE = 503


def make_handler(connection: sqlite3.Connection) -> type[BaseHTTPRequestHandler]:
    class Handler(BaseHTTPRequestHandler):
        def do_GET(self) -> None:
            if self.path == "/healthz":
                self.send_json(OK, {"status": "ok"})
            elif self.path == "/readyz":
                ready = database_is_ready(connection)
                self.send_json(OK if ready else UNAVAILABLE, {"status": "ready" if ready else "not_ready"})
            else:
                self.send_json(NOT_FOUND, {"error": "not_found"})

        def send_json(self, status: int, body: dict[str, str]) -> None:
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
    ensure_parent(database)
    connection = open_store(database)
    return ThreadingHTTPServer(("0.0.0.0", port), make_handler(connection))


def main() -> None:
    database = os.environ[DATABASE_ENV]
    port = int(os.environ.get(PORT_ENV, DEFAULT_PORT))
    build_server(database, port).serve_forever()


if __name__ == "__main__":
    main()
