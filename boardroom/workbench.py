"""HTTP client for Workbench's Boardroom contract. Standard library only.

Boardroom pulls from Workbench; Workbench never writes into Boardroom. The only thing
Boardroom sends back is an ask resolution. See docs/workbench-sync.md for the contract.
"""

import http.client
import json
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path
from typing import Any

URL_ENV = "WORKBENCH_URL"
TOKEN_FILE_ENV = "WORKBENCH_TOKEN_FILE"
TOKEN_ENV = "WORKBENCH_SYNC_TOKEN"
DEFAULT_TIMEOUT = 30.0
SYNC_PATH = "/api/boardroom/sync"
OPEN_ASKS_PATH = "/api/boardroom/asks"
RESOLVE_PATH = "/api/boardroom/asks/{ask_id}/resolve"
FEED_STREAMS = ("tasks", "events", "runs")
# What Boardroom stores and lists. The feed fills tasks, task_events, usage (dispatch events) and
# run_metrics; Workbench has no source for mcp_calls or auth_daily, so those stay empty.
RESOURCES = ("tasks", "usage", "task_events", "run_metrics", "mcp_calls", "auth_daily")


class WorkbenchError(Exception):
    """A Workbench request failed. The message never contains the token."""

    def __init__(self, message: str, status: int | None = None) -> None:
        super().__init__(message)
        self.status = status


class WorkbenchClient:
    def __init__(self, base_url: str, token: str | None = None, timeout: float = DEFAULT_TIMEOUT) -> None:
        self.base_url = base_url.rstrip("/")
        self._token = token
        self.timeout = timeout

    def __repr__(self) -> str:
        return f"WorkbenchClient(base_url={self.base_url!r})"

    def changes(self, cursor: str | None, limit: int) -> dict[str, Any]:
        """One page of GET /api/boardroom/sync: tasks, events and runs after the cursor, the next cursor and more."""
        query = {"limit": str(limit)}
        if cursor:
            query["cursor"] = cursor
        body = self._request("GET", f"{SYNC_PATH}?{urllib.parse.urlencode(query)}", None)
        if not isinstance(body, dict):
            raise WorkbenchError("sync: response is not an object")
        for stream in FEED_STREAMS:
            if not isinstance(body.get(stream), list):
                raise WorkbenchError(f"sync: response has no {stream} list")
        if not isinstance(body.get("cursor"), str) or not body["cursor"]:
            raise WorkbenchError("sync: response has no cursor")
        if not isinstance(body.get("more", False), bool):
            raise WorkbenchError("sync: more is not true or false")
        return body

    def open_asks(self) -> list[dict[str, Any]]:
        body = self._request("GET", OPEN_ASKS_PATH, None)
        items = body.get("items") if isinstance(body, dict) else None
        if not isinstance(items, list):
            raise WorkbenchError("asks: response has no items list")
        for ask in items:
            if not isinstance(ask, dict) or "id" not in ask or not isinstance(ask.get("body"), dict):
                raise WorkbenchError("asks: an ask has no id or body")
            if "version" not in ask["body"]:
                raise WorkbenchError("asks: an ask has no version")
        return items

    def resolve_ask(self, ask_id: str, version: int, outcome: str, approver: str | None) -> None:
        payload: dict[str, Any] = {"version": version, "outcome": outcome}
        if approver:
            payload["approver"] = approver
            payload["telegram_user_id"] = approver
        self._request("POST", RESOLVE_PATH.format(ask_id=urllib.parse.quote(ask_id, safe="")), payload)

    def _request(self, method: str, path: str, payload: dict[str, Any] | None) -> Any:
        data = None if payload is None else json.dumps(payload).encode("utf-8")
        request = urllib.request.Request(self.base_url + path, data=data, method=method)
        request.add_header("Accept", "application/json")
        if data is not None:
            request.add_header("Content-Type", "application/json")
        if self._token:
            request.add_header("Authorization", f"Bearer {self._token}")
        try:
            with urllib.request.urlopen(request, timeout=self.timeout) as response:
                raw = response.read()
        except urllib.error.HTTPError as error:
            raise WorkbenchError(f"{method} {path.split('?')[0]}: HTTP {error.code}", error.code) from None
        except (urllib.error.URLError, OSError, http.client.HTTPException) as error:
            reason = getattr(error, "reason", error)
            raise WorkbenchError(f"{method} {path.split('?')[0]}: {type(reason).__name__}") from None
        if not raw:
            return {}
        try:
            return json.loads(raw)
        except ValueError:
            raise WorkbenchError(f"{method} {path.split('?')[0]}: response is not JSON") from None


def client_from_environment(environ: dict[str, str]) -> WorkbenchClient | None:
    base_url = environ.get(URL_ENV, "").strip()
    if not base_url:
        return None
    token_file = environ.get(TOKEN_FILE_ENV, "").strip()
    if token_file:
        token = Path(token_file).read_text(encoding="utf-8")
    else:
        token = environ.get(TOKEN_ENV, "")
    return WorkbenchClient(base_url, token.strip() or None)
