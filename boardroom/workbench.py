"""Read-only HTTP client for the Workbench sync API. Standard library only.

Boardroom pulls from Workbench; Workbench never writes into Boardroom. The only thing
Boardroom sends back is an ask_resolved event. See docs/workbench-sync.md for the contract.
"""

import json
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path
from typing import Any

URL_ENV = "WORKBENCH_URL"
TOKEN_FILE_ENV = "WORKBENCH_TOKEN_FILE"
DEFAULT_TIMEOUT = 30.0
RESOURCES = ("tasks", "usage", "task_events", "run_metrics", "mcp_calls", "auth_daily")


class WorkbenchError(Exception):
    """A Workbench request failed. The message never contains the token."""


class WorkbenchClient:
    def __init__(self, base_url: str, token: str | None = None, timeout: float = DEFAULT_TIMEOUT) -> None:
        self.base_url = base_url.rstrip("/")
        self._token = token
        self.timeout = timeout

    def __repr__(self) -> str:
        return f"WorkbenchClient(base_url={self.base_url!r})"

    def changed(self, resource: str, updated_after: str | None, after_id: str | None, limit: int) -> list[dict[str, Any]]:
        if resource not in RESOURCES:
            raise ValueError(f"unknown Workbench resource: {resource}")
        query: dict[str, str] = {"limit": str(limit)}
        if updated_after is not None:
            query["updated_after"] = updated_after
        if after_id is not None:
            query["after_id"] = after_id
        path = f"/api/v1/sync/{resource}?{urllib.parse.urlencode(query)}"
        body = self._request("GET", path, None)
        items = body.get("items") if isinstance(body, dict) else None
        if not isinstance(items, list):
            raise WorkbenchError(f"{resource}: response has no items list")
        return items

    def post_ask_resolved(self, payload: dict[str, Any]) -> None:
        self._request("POST", "/api/v1/events", {"type": "ask_resolved", **payload})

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
            raise WorkbenchError(f"{method} {path.split('?')[0]}: HTTP {error.code}") from None
        except (urllib.error.URLError, OSError) as error:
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
    token = None
    token_file = environ.get(TOKEN_FILE_ENV, "").strip()
    if token_file:
        token = Path(token_file).read_text(encoding="utf-8").strip() or None
    return WorkbenchClient(base_url, token)
