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
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

TOKEN_FILE_ENV = "GITHUB_TOKEN_FILE"
REPOS_ENV = "BOARDROOM_GITHUB_REPOS"
API_URL_ENV = "GITHUB_API_URL"
DEFAULT_API_URL = "https://api.github.com"
DEFAULT_TIMEOUT = 30.0
PER_PAGE = 100
MAX_PAGES = 50
SEARCH_LIMIT = 1000  # GitHub lists no more runs than this per search, though total_count can say there are more
NEXT_LINK = re.compile(r'<([^>]+)>;\s*rel="next"')
REPO_PATTERN = re.compile(r"^[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+$")


class GitHubError(Exception):
    """A GitHub request failed. The message never contains the token."""


class SearchLimitError(GitHubError):
    """The search matches more items than GitHub will list for it."""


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

    def _pages(self, path: str, key: str | None, params: dict[str, Any], limit: int | None = None) -> list[dict[str, Any]]:
        """Every item of the list, or an error: a list cut short is never returned as if it were whole.

        total_count is read from the first page, because GitHub answers 0 on a page past its search limit.
        """
        url: str | None = f"{self.api_url}/{path}?{urllib.parse.urlencode({**params, 'per_page': PER_PAGE})}"
        items: list[dict[str, Any]] = []
        total: int | None = None
        for _ in range(MAX_PAGES):
            body, url = self._get(url)
            page = body.get(key) if key and isinstance(body, dict) else body
            if not isinstance(page, list):
                raise GitHubError(f"GitHub {path} returned an unexpected body")
            if key and total is None:
                total = body.get("total_count")
                if not isinstance(total, int):
                    raise GitHubError(f"GitHub {path} returned no total_count")
                if limit is not None and total > limit:
                    raise SearchLimitError(f"GitHub {path} matches {total} items but lists only {limit}")
            items.extend(page)
            if url is None:
                break
        else:
            raise GitHubError(f"GitHub {path} has more than {MAX_PAGES} pages")
        if total is None:
            return items
        # An item added while paging pushes earlier ones onto the next page, where they are listed again.
        unique = list({item["id"]: item for item in items}.values())
        if len(unique) < total:
            raise GitHubError(f"GitHub {path} listed {len(unique)} of {total} items")
        return unique

    def runs(self, repo: str, since_day: str) -> list[dict[str, Any]]:
        """Every run created since the day. A range with more runs than one search lists is halved until each part fits."""
        path = f"repos/{repo}/actions/runs"

        def search(created: str) -> list[dict[str, Any]]:
            return self._pages(path, "workflow_runs", {"created": created}, SEARCH_LIMIT)

        def between(first: datetime, last: datetime) -> list[dict[str, Any]]:
            try:
                return search(f"{first:%Y-%m-%dT%H:%M:%SZ}..{last:%Y-%m-%dT%H:%M:%SZ}")
            except SearchLimitError:
                if first >= last:
                    raise
            middle = first + timedelta(seconds=int((last - first).total_seconds()) // 2)
            return between(middle + timedelta(seconds=1), last) + between(first, middle)

        try:
            return search(f">={since_day}")
        except SearchLimitError:
            since = datetime.strptime(since_day, "%Y-%m-%d").replace(tzinfo=timezone.utc)
            return between(since, max(since, datetime.now(timezone.utc).replace(microsecond=0)))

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
