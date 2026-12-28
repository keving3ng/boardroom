"""Read-only GitHub Actions client for the OKR collectors. Standard library only.

The token is read from a file (the vault mounts kv/services/boardroom/<name> there). It is
never logged, and error messages never contain it.
"""

from __future__ import annotations

import json
import re
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path
from typing import Any

TOKEN_FILE_ENV = "GITHUB_TOKEN_FILE"
REPOS_ENV = "BOARDROOM_GITHUB_REPOS"
API_URL_ENV = "GITHUB_API_URL"
DEFAULT_API_URL = "https://api.github.com"
DEFAULT_TIMEOUT = 30.0
PER_PAGE = 100
MAX_PAGES = 50
NEXT_LINK = re.compile(r'<([^>]+)>;\s*rel="next"')
REPO_PATTERN = re.compile(r"^[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+$")


class GitHubError(Exception):
    """A GitHub request failed. The message never contains the token."""


class GitHubClient:
    def __init__(self, token: str, api_url: str = DEFAULT_API_URL, timeout: float = DEFAULT_TIMEOUT) -> None:
        self._token = token
        self.api_url = api_url.rstrip("/")
        self.timeout = timeout

    def __repr__(self) -> str:
        return f"GitHubClient(api_url={self.api_url!r})"

    def _get(self, url: str) -> tuple[Any, str | None]:
        request = urllib.request.Request(url, headers={
            "Accept": "application/vnd.github+json",
            "Authorization": f"Bearer {self._token}",
            "X-GitHub-Api-Version": "2022-11-28",
            "User-Agent": "boardroom-okr-collector",
        })
        try:
            with urllib.request.urlopen(request, timeout=self.timeout) as response:
                body = json.loads(response.read() or b"null")
                match = NEXT_LINK.search(response.headers.get("Link", "") or "")
                return body, match.group(1) if match else None
        except urllib.error.HTTPError as error:
            raise GitHubError(f"GitHub {urllib.parse.urlsplit(url).path} returned HTTP {error.code}") from None
        except (urllib.error.URLError, TimeoutError, OSError, json.JSONDecodeError) as error:
            raise GitHubError(f"GitHub {urllib.parse.urlsplit(url).path} failed: {type(error).__name__}") from None

    def _pages(self, path: str, key: str | None, params: dict[str, Any]) -> list[dict[str, Any]]:
        url: str | None = f"{self.api_url}/{path}?{urllib.parse.urlencode({**params, 'per_page': PER_PAGE})}"
        items: list[dict[str, Any]] = []
        for _ in range(MAX_PAGES):
            if url is None:
                break
            body, url = self._get(url)
            page = body.get(key, []) if key else body
            if not isinstance(page, list):
                raise GitHubError(f"GitHub {path} returned an unexpected body")
            items.extend(page)
        return items

    def runs(self, repo: str, since_day: str) -> list[dict[str, Any]]:
        return self._pages(f"repos/{repo}/actions/runs", "workflow_runs", {"created": f">={since_day}"})

    def jobs(self, repo: str, run_id: Any) -> list[dict[str, Any]]:
        return self._pages(f"repos/{repo}/actions/runs/{run_id}/jobs", "jobs", {"filter": "all"})

    def pulls(self, repo: str, head: str) -> list[dict[str, Any]] | None:
        """Every PR, open or closed, from the branch `head` (owner:branch); None when GitHub will not say."""
        try:
            return self._pages(f"repos/{repo}/pulls", None, {"head": head, "state": "all"})
        except GitHubError:
            return None

    def annotations(self, repo: str, job_id: Any) -> list[str] | None:
        try:
            items = self._pages(f"repos/{repo}/check-runs/{job_id}/annotations", None, {})
        except GitHubError:
            return None
        return [item.get("message") or "" for item in items]


def repos_from_environment(environ: dict[str, str]) -> list[str]:
    repos = [name.strip() for name in environ.get(REPOS_ENV, "").split(",") if name.strip()]
    bad = [name for name in repos if not REPO_PATTERN.match(name) or {".", ".."} & set(name.split("/"))]
    if bad:
        raise ValueError(f"{REPOS_ENV} entries must look like owner/repo")
    return repos


def client_from_environment(environ: dict[str, str]) -> GitHubClient | None:
    token_file = environ.get(TOKEN_FILE_ENV)
    if not token_file:
        return None
    token = Path(token_file).read_text(encoding="utf-8").strip()
    if not token:
        raise ValueError(f"{TOKEN_FILE_ENV} points at an empty file")
    return GitHubClient(token, environ.get(API_URL_ENV, DEFAULT_API_URL))
