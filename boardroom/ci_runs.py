"""Stored pull request workflow runs, so CI time per PR never depends on how much history GitHub still shows.

GitHub is asked only for the last days, and run.pull_requests cannot identify a PR later on: it lists the
PRs open *now* on the run's branch, so it empties on merge and can name a newer PR once a branch is reused.
Every pull_request run is therefore kept here with the PR it belonged to when it was first seen:

1. the newest PR of the run's branch created no later than the run (pulls API), else
2. the PR the run lists, trusted only the first time the run is seen.

A stored number is never replaced, and a run stored as green stays as it was, so a later re-run of it
cannot move a PR to another day. Runs still without a number are grouped by okr_rules.ci_per_pr_rows.
"""

from __future__ import annotations

import sqlite3
from datetime import datetime, timezone
from typing import Any, Callable, Iterable

from boardroom import okr_rules

SCHEMA = """
CREATE TABLE IF NOT EXISTS ci_pr_runs (
    repo TEXT NOT NULL,
    run_id TEXT NOT NULL,
    head TEXT NOT NULL,
    head_sha TEXT NOT NULL,
    pr INTEGER,
    status TEXT,
    conclusion TEXT,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    seen_at TEXT NOT NULL,
    PRIMARY KEY (repo, run_id)
);
"""

Run = tuple[str, dict[str, Any]]
Read = Callable[[Callable[[sqlite3.Connection], Any]], Any]
ListPulls = Callable[[str, str], "list[dict[str, Any]] | None"]


def _iso(moment: datetime) -> str:
    return moment.astimezone(timezone.utc).isoformat(timespec="seconds")


def _head(repo: str, run: dict[str, Any]) -> tuple[str, bool]:
    """The run's branch as owner:branch, and whether that names a branch the pulls API can find."""
    source = run.get("head_repository", {"owner": {"login": repo.split("/")[0]}})
    owner = ((source or {}).get("owner") or {}).get("login") or ""  # a deleted fork has no repository
    branch = run.get("head_branch") or ""
    return f"{owner}:{branch}", bool(owner and branch)


def _owning_pull(pulls: list[dict[str, Any]], created: datetime) -> int | None:
    opened = [(moment, pull["number"]) for pull in pulls
              if (moment := okr_rules.parse_time(pull.get("created_at"))) is not None and moment <= created]
    return max(opened)[1] if opened else None


def remember(read: Read, runs: Iterable[Run], list_pulls: ListPulls, now: datetime) -> None:
    """Store the fetched pull_request runs. GitHub is asked only about runs with no stored PR number."""
    stored = read(lambda db: {(row["repo"], row["run_id"]): row["pr"]
                              for row in db.execute("SELECT repo, run_id, pr FROM ci_pr_runs")})
    pulls: dict[tuple[str, str], list[dict[str, Any]] | None] = {}
    rows = []
    for repo, run in runs:
        created, updated = okr_rules.parse_time(run.get("created_at")), okr_rules.parse_time(run.get("updated_at"))
        if run.get("event") != "pull_request" or created is None or updated is None or not run.get("head_sha"):
            continue
        run_id = str(run["id"])
        head, searchable = _head(repo, run)
        number = stored.get((repo, run_id))
        if number is None and searchable:
            if (repo, head) not in pulls:
                pulls[repo, head] = list_pulls(repo, head)
            number = _owning_pull(pulls[repo, head] or [], created)
        if number is None and (repo, run_id) not in stored:
            number = next((pull.get("number") for pull in run.get("pull_requests") or []), None)
        rows.append((repo, run_id, head, run["head_sha"], number, run.get("status"), run.get("conclusion"),
                     _iso(created), _iso(updated), _iso(now)))

    def write(db: sqlite3.Connection) -> None:
        green = ", ".join("?" * len(okr_rules.GREEN_CONCLUSIONS))
        with db:
            for row in rows:
                db.execute(
                    "INSERT INTO ci_pr_runs (repo, run_id, head, head_sha, pr, status, conclusion, created_at, "
                    "updated_at, seen_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?) "
                    "ON CONFLICT (repo, run_id) DO UPDATE SET pr = COALESCE(pr, excluded.pr)", row)
                db.execute(
                    "UPDATE ci_pr_runs SET status = ?, conclusion = ?, updated_at = ? WHERE repo = ? AND run_id = ? "
                    f"AND NOT (COALESCE(status, 'completed') = 'completed' AND COALESCE(conclusion, '') IN ({green}))",
                    (row[5], row[6], row[8], row[0], row[1], *okr_rules.GREEN_CONCLUSIONS))

    read(write)


def _all_runs(db: sqlite3.Connection) -> list[Run]:
    return [(row["repo"], {"id": row["run_id"], "event": "pull_request", "head_branch": row["head"], "head_sha": row["head_sha"],
                           "pull_requests": [] if row["pr"] is None else [{"number": row["pr"]}],
                           "status": row["status"], "conclusion": row["conclusion"],
                           "created_at": row["created_at"], "updated_at": row["updated_at"]})
            for row in db.execute("SELECT * FROM ci_pr_runs")]


def _days_to_state(db: sqlite3.Connection, since: str, days: list[str], now: datetime) -> list[str]:
    """The window, plus the oldest fetched day if it was stated before: its runs can still change it.

    A day settled (collected after it ended) before any run was stored keeps its value, because the
    store may hold less of its history than that collection saw.
    """
    started = db.execute("SELECT MIN(seen_at) FROM ci_pr_runs").fetchone()[0] or _iso(now)
    collected = dict(db.execute("SELECT day, collected_at FROM metric_values WHERE metric = ? AND day >= ?",
                                (okr_rules.CI_PER_PR_MEDIAN, since)).fetchall())
    settled_before = {day for day, moment in collected.items() if day < moment[:10] and moment < started}
    return [day for day in ([since] if since in collected and since not in days else []) + days
            if day not in settled_before]


def rows(read: Read, since: str, days: list[str], now: datetime) -> list[dict[str, Any]]:
    return okr_rules.ci_per_pr_rows(read(_all_runs), read(lambda db: _days_to_state(db, since, days, now)))
