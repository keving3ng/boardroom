"""Scheduled OKR collector jobs with heartbeats and missed-run alerts.

Each job fetches its source (GitHub Actions, the synced Workbench feed, service restarts),
applies the rules in boardroom.okr_rules and upserts one value per metric per UTC day into
metric_values. OKRs whose `metric` names a series get the same daily values in okr_values.
Every run updates the job's heartbeat; a watchdog raises an alert when a job has gone more
than two intervals without a successful run, and resolves it on the next success.
An open alert is posted again on each check until one post succeeds.
"""

from __future__ import annotations

import json
import logging
import sqlite3
import sys
import threading
import urllib.error
import urllib.request
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Callable

from boardroom import ci_runs, github, okr_rules, process_review
from boardroom.store import InvalidInput

log = logging.getLogger(__name__)

INTERVAL_ENV = "BOARDROOM_COLLECT_INTERVAL"
DEFAULT_INTERVAL = 3600.0
RUNNER_LABEL_ENV = "BOARDROOM_RUNNER_LABEL"
MAX_RUNNERS_ENV = "BOARDROOM_MAX_RUNNERS"
DEFAULT_MAX_RUNNERS = 16
HUMAN_ACTOR_ENV = "BOARDROOM_HUMAN_ACTOR"
CONTROLLER_LOG_ENV = "BOARDROOM_CONTROLLER_LOG"
ALERT_WEBHOOK_FILE_ENV = "BOARDROOM_ALERT_WEBHOOK_FILE"
GITHUB_WINDOW_DAYS = 7
FEED_WINDOW_DAYS = 30
RESTART_WINDOW_DAYS = 30
MISSED_AFTER_INTERVALS = 2
MISSED_SLACK_SECONDS = 300.0
WATCH_EVERY_SECONDS = 60.0
MISSED_RUN = "missed_run"
FEED_LIMIT = 100000
ERROR_LIMIT = 500

GITHUB_ACTIONS = "github_actions"
WORKBENCH_FEED = "workbench_feed"
RESTARTS = "restarts"
JOB_METRICS = {
    GITHUB_ACTIONS: (okr_rules.PICKUP_P50, okr_rules.PICKUP_P90, okr_rules.PEAK_QUEUE_P90, okr_rules.RUNNER_SUCCESS,
                     okr_rules.MINUTES_SHARE, okr_rules.CI_PER_PR_MEDIAN, okr_rules.CI_PER_PR_P90),
    WORKBENCH_FEED: (okr_rules.AGENT_COMPLETION, okr_rules.AUTH_COVERAGE, okr_rules.POLICY_BLOCKS,
                     okr_rules.POLICY_BLOCKS_7D, okr_rules.POLICY_COVERAGE),
    RESTARTS: (okr_rules.RECOVERY_MEAN,),
    process_review.JOB: process_review.METRICS,
}

COLLECTOR_SCHEMA = """
CREATE TABLE IF NOT EXISTS metric_values (
    metric TEXT NOT NULL,
    day TEXT NOT NULL,
    value REAL,
    detail TEXT NOT NULL,
    job TEXT NOT NULL,
    collected_at TEXT NOT NULL,
    PRIMARY KEY (metric, day)
);
CREATE TABLE IF NOT EXISTS collector_jobs (
    job TEXT PRIMARY KEY,
    interval_seconds REAL NOT NULL,
    registered_at TEXT NOT NULL,
    last_started_at TEXT,
    last_finished_at TEXT,
    last_success_at TEXT,
    last_status TEXT,
    last_error TEXT,
    last_rows INTEGER NOT NULL DEFAULT 0
);
CREATE TABLE IF NOT EXISTS collector_runs (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    job TEXT NOT NULL,
    started_at TEXT NOT NULL,
    finished_at TEXT,
    status TEXT NOT NULL,
    rows INTEGER NOT NULL DEFAULT 0,
    error TEXT
);
CREATE TABLE IF NOT EXISTS alerts (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    job TEXT NOT NULL,
    kind TEXT NOT NULL,
    message TEXT NOT NULL,
    raised_at TEXT NOT NULL,
    resolved_at TEXT,
    notified_at TEXT
);
CREATE TABLE IF NOT EXISTS service_restarts (
    service TEXT NOT NULL,
    started_at TEXT NOT NULL,
    start_event TEXT NOT NULL,
    ready_at TEXT,
    end_event TEXT,
    recorded_by TEXT NOT NULL,
    PRIMARY KEY (service, started_at)
);
"""

Read = Callable[[Callable[[sqlite3.Connection], Any]], Any]


@dataclass
class Job:
    name: str
    interval: float
    collect: Callable[[datetime, Read], list[dict[str, Any]]]


def iso(moment: datetime) -> str:
    return moment.astimezone(timezone.utc).isoformat(timespec="seconds")


def ensure_collector_schema(connection: sqlite3.Connection) -> None:
    connection.executescript(COLLECTOR_SCHEMA)
    if "notified_at" not in {row[1] for row in connection.execute("PRAGMA table_info(alerts)")}:
        # Nothing recorded whether older alerts were sent, so the open ones are posted once more.
        connection.execute("ALTER TABLE alerts ADD COLUMN notified_at TEXT")
    connection.executescript(ci_runs.SCHEMA)
    connection.commit()


def register(connection: sqlite3.Connection, jobs: list[Job], now: datetime) -> None:
    names = [job.name for job in jobs]
    unconfigured = f"job NOT IN ({', '.join('?' * len(names))})"
    with connection:
        connection.execute(
            f"UPDATE alerts SET resolved_at = ? WHERE resolved_at IS NULL AND kind = ? AND {unconfigured}",
            (iso(now), MISSED_RUN, *names),
        )
        for job in jobs:
            connection.execute(
                "INSERT INTO collector_jobs (job, interval_seconds, registered_at) VALUES (?, ?, ?) "
                "ON CONFLICT (job) DO UPDATE SET interval_seconds = excluded.interval_seconds",
                (job.name, job.interval, iso(now)),
            )


def write_rows(connection: sqlite3.Connection, job: str, rows: list[dict[str, Any]], now: datetime) -> int:
    """Upsert daily values; mirror non-empty ones into okr_values for OKRs linked to the metric.

    An empty day removes the collector's earlier OKR value only on proof that the day was restated: the row says
    so ("retract"), or every input stored as that value's "sources" is still "visible" to this run. Inputs that a
    collection window no longer reaches prove nothing, so the value stays.
    """
    stamp = iso(now)
    with connection:
        for row in rows:
            previous = connection.execute("SELECT detail FROM metric_values WHERE metric = ? AND day = ?",
                                          (row["metric"], row["day"])).fetchone()
            detail = {**row["detail"], "sources": row["sources"]} if row.get("sources") else row["detail"]
            connection.execute(
                "INSERT INTO metric_values (metric, day, value, detail, job, collected_at) VALUES (?, ?, ?, ?, ?, ?) "
                "ON CONFLICT (metric, day) DO UPDATE SET value = excluded.value, detail = excluded.detail, "
                "job = excluded.job, collected_at = excluded.collected_at",
                (row["metric"], row["day"], row["value"], json.dumps(detail, sort_keys=True), job, stamp),
            )
            if row["value"] is None:
                sources = json.loads(previous[0]).get("sources") if previous else None
                if row.get("retract") or (sources and row.get("visible", set()).issuperset(sources)):
                    connection.execute(
                        "DELETE FROM okr_values WHERE day = ? AND recorded_by = ? "
                        "AND okr_id IN (SELECT id FROM okrs WHERE metric = ?)",
                        (row["day"], f"collector:{job}", row["metric"]),
                    )
                continue
            for (okr_id,) in connection.execute("SELECT id FROM okrs WHERE metric = ?", (row["metric"],)).fetchall():
                connection.execute(
                    "INSERT INTO okr_values (okr_id, day, value, recorded_at, recorded_by) VALUES (?, ?, ?, ?, ?) "
                    "ON CONFLICT (okr_id, day) DO UPDATE SET value = excluded.value, "
                    "recorded_at = excluded.recorded_at, recorded_by = excluded.recorded_by",
                    (okr_id, row["day"], row["value"], stamp, f"collector:{job}"),
                )
    return len(rows)


def run_job(
    connection: sqlite3.Connection, lock: threading.Lock, job: Job, clock: Callable[[], datetime] | None = None
) -> dict[str, Any]:
    """Run one job: heartbeat at start, fetch without the lock, store rows, heartbeat at the end."""
    clock = clock or (lambda: datetime.now(timezone.utc))
    started = clock()

    def read(action: Callable[[sqlite3.Connection], Any]) -> Any:
        with lock:
            return action(connection)

    with lock, connection:
        run_id = connection.execute(
            "INSERT INTO collector_runs (job, started_at, status) VALUES (?, ?, 'running')", (job.name, iso(started))
        ).lastrowid
        connection.execute(
            "UPDATE collector_jobs SET last_started_at = ?, last_status = 'running' WHERE job = ?",
            (iso(started), job.name),
        )
    count = 0
    try:
        partial = None
        try:
            rows = job.collect(started, read)
        except okr_rules.PartialRun as error:
            rows, partial = error.rows, error.cause
        with lock:
            count = write_rows(connection, job.name, rows, started)
        if partial is not None:
            raise partial
    except Exception as error:
        message = f"{type(error).__name__}: {error}"[:ERROR_LIMIT]
        finished = iso(clock())
        with lock, connection:
            connection.execute("UPDATE collector_runs SET finished_at = ?, status = 'failed', rows = ?, error = ? "
                               "WHERE id = ?", (finished, count, message, run_id))
            connection.execute(
                "UPDATE collector_jobs SET last_finished_at = ?, last_status = 'failed', last_error = ? WHERE job = ?",
                (finished, message, job.name),
            )
        return {"job": job.name, "status": "failed", "error": message}
    finished = iso(clock())
    with lock, connection:
        connection.execute("UPDATE collector_runs SET finished_at = ?, status = 'ok', rows = ? WHERE id = ?",
                           (finished, count, run_id))
        connection.execute(
            "UPDATE collector_jobs SET last_finished_at = ?, last_success_at = ?, last_status = 'ok', "
            "last_error = NULL, last_rows = ? WHERE job = ?",
            (finished, finished, count, job.name),
        )
        connection.execute("UPDATE alerts SET resolved_at = ? WHERE job = ? AND kind = ? AND resolved_at IS NULL",
                           (finished, job.name, MISSED_RUN))
    return {"job": job.name, "status": "ok", "rows": count}


def missed_after(interval: float) -> float:
    return MISSED_AFTER_INTERVALS * interval + MISSED_SLACK_SECONDS


def check_missed(
    connection: sqlite3.Connection, now: datetime, configured: set[str] | None = None
) -> list[dict[str, Any]]:
    """Raise one open missed_run alert per job that has had no successful run for too long."""
    raised = []
    with connection:
        for row in connection.execute("SELECT * FROM collector_jobs ORDER BY job").fetchall():
            if configured is not None and row["job"] not in configured:
                continue
            since = okr_rules.parse_time(row["last_success_at"] or row["registered_at"])
            if since is None or (now - since).total_seconds() <= missed_after(row["interval_seconds"]):
                continue
            open_alert = connection.execute(
                "SELECT 1 FROM alerts WHERE job = ? AND kind = ? AND resolved_at IS NULL", (row["job"], MISSED_RUN)
            ).fetchone()
            if open_alert:
                continue
            last = row["last_success_at"] or "never"
            message = (f"collector {row['job']} missed its run: no successful run since {last} "
                       f"(expected every {int(row['interval_seconds'])} s)")
            if row["last_error"]:
                message += f"; last error: {row['last_error']}"
            alert_id = connection.execute(
                "INSERT INTO alerts (job, kind, message, raised_at) VALUES (?, ?, ?, ?)",
                (row["job"], MISSED_RUN, message, iso(now)),
            ).lastrowid
            raised.append({"id": alert_id, "job": row["job"], "kind": MISSED_RUN, "message": message,
                           "raised_at": iso(now)})
    return raised


def reconcile_alerts(
    connection: sqlite3.Connection, kind: str, wanted: dict[str, str], now: datetime
) -> list[dict[str, Any]]:
    raised = []
    with connection:
        open_jobs = {
            row[0] for row in connection.execute("SELECT job FROM alerts WHERE kind = ? AND resolved_at IS NULL", (kind,))
        }
        for job in sorted(open_jobs - wanted.keys()):
            connection.execute("UPDATE alerts SET resolved_at = ? WHERE job = ? AND kind = ? AND resolved_at IS NULL",
                               (iso(now), job, kind))
        for job, message in wanted.items():
            if job in open_jobs:
                continue
            alert_id = connection.execute(
                "INSERT INTO alerts (job, kind, message, raised_at) VALUES (?, ?, ?, ?)", (job, kind, message, iso(now))
            ).lastrowid
            raised.append({"id": alert_id, "job": job, "kind": kind, "message": message, "raised_at": iso(now)})
    return raised


def unnotified_alerts(connection: sqlite3.Connection) -> list[dict[str, Any]]:
    """Open alerts no post has succeeded for yet, oldest first."""
    rows = connection.execute("SELECT id, job, kind, message, raised_at FROM alerts "
                              "WHERE resolved_at IS NULL AND notified_at IS NULL ORDER BY id").fetchall()
    return [dict(row) for row in rows]


def mark_notified(connection: sqlite3.Connection, alert_id: int, now: datetime) -> None:
    with connection:
        connection.execute("UPDATE alerts SET notified_at = ? WHERE id = ?", (iso(now), alert_id))


def due(connection: sqlite3.Connection, job: Job, now: datetime) -> bool:
    row = connection.execute("SELECT last_started_at FROM collector_jobs WHERE job = ?", (job.name,)).fetchone()
    last = okr_rules.parse_time(row[0]) if row else None
    return last is None or (now - last).total_seconds() >= job.interval


def list_alerts(connection: sqlite3.Connection, open_only: bool = False) -> list[dict[str, Any]]:
    where = "WHERE resolved_at IS NULL " if open_only else ""
    rows = connection.execute(f"SELECT * FROM alerts {where}ORDER BY id DESC LIMIT 200").fetchall()
    return [dict(row) for row in rows]


def collector_status(connection: sqlite3.Connection, now: datetime | None = None) -> dict[str, Any]:
    now = now or datetime.now(timezone.utc)
    jobs = []
    for row in connection.execute("SELECT * FROM collector_jobs ORDER BY job").fetchall():
        entry = dict(row)
        since = okr_rules.parse_time(row["last_success_at"] or row["registered_at"])
        entry["overdue"] = since is not None and (now - since).total_seconds() > missed_after(row["interval_seconds"])
        entry["metrics"] = list(JOB_METRICS.get(row["job"], ()))
        jobs.append(entry)
    latest = connection.execute(
        "SELECT metric, MAX(day) AS day, COUNT(value) AS days_with_value FROM metric_values GROUP BY metric ORDER BY metric"
    ).fetchall()
    return {"jobs": jobs, "series": [dict(row) for row in latest], "open_alerts": list_alerts(connection, True)}


def list_metric_values(connection: sqlite3.Connection, metric: str) -> list[dict[str, Any]]:
    rows = connection.execute(
        "SELECT day, value, detail, job, collected_at FROM metric_values WHERE metric = ? ORDER BY day", (metric,)
    ).fetchall()
    return [{**dict(row), "detail": json.loads(row["detail"])} for row in rows]


def list_metrics(connection: sqlite3.Connection) -> list[str]:
    return [row[0] for row in connection.execute("SELECT DISTINCT metric FROM metric_values ORDER BY metric")]


def _moment(fields: dict[str, Any], name: str, required: bool) -> str | None:
    value = fields.get(name)
    if value is None and not required:
        return None
    moment = okr_rules.parse_time(value)
    if moment is None:
        raise InvalidInput(f"{name} must be an ISO-8601 time or Unix seconds")
    return iso(moment)


def _event_name(fields: dict[str, Any], name: str) -> str:
    value = fields.get(name)
    if not isinstance(value, str) or not 0 < len(value.strip()) <= 200:
        raise InvalidInput(f"{name} must name the event in 1 to 200 characters")
    return value.strip()


def record_restart(connection: sqlite3.Connection, fields: Any, participant: str) -> dict[str, Any]:
    """Store a runner or controller restart; posting ready_at later for the same start completes it."""
    if not isinstance(fields, dict):
        raise InvalidInput("body must be a JSON object")
    service = fields.get("service")
    if not isinstance(service, str) or not 0 < len(service) <= 64 or not service.replace("-", "").replace(
            "_", "").replace(".", "").replace(":", "").isalnum():
        raise InvalidInput('service must be 1-64 letters, digits, ".", "_", ":" or "-"')
    started_at = _moment(fields, "started_at", True)
    ready_at = _moment(fields, "ready_at", False)
    if ready_at is not None and ready_at < started_at:
        raise InvalidInput("ready_at must not be before started_at")
    start_event = _event_name(fields, "start_event")
    end_event = _event_name(fields, "end_event") if ready_at is not None else None
    with connection:
        _upsert_restart(connection, service, started_at, start_event, ready_at, end_event, participant)
    row = connection.execute("SELECT * FROM service_restarts WHERE service = ? AND started_at = ?",
                             (service, started_at)).fetchone()
    return dict(row)


def _upsert_restart(connection: sqlite3.Connection, service: str, started_at: str, start_event: str,
                    ready_at: str | None, end_event: str | None, recorded_by: str) -> None:
    connection.execute(
        "INSERT INTO service_restarts (service, started_at, start_event, ready_at, end_event, recorded_by) "
        "VALUES (?, ?, ?, ?, ?, ?) ON CONFLICT (service, started_at) DO UPDATE SET "
        "ready_at = COALESCE(service_restarts.ready_at, excluded.ready_at), "
        "end_event = COALESCE(service_restarts.end_event, excluded.end_event)",
        (service, started_at, start_event, ready_at, end_event, recorded_by),
    )


def restarts_from_log(lines: list[str]) -> list[dict[str, Any]]:
    """Controller log, JSON lines: {"ts", "service", "event": "restart"|"ready", "detail"?}.

    A restart opens for its service; the next ready line for the same service closes it.
    Lines that are not JSON or carry other events are ignored.
    """
    open_by_service: dict[str, dict[str, Any]] = {}
    restarts: list[dict[str, Any]] = []
    for line in lines:
        try:
            entry = json.loads(line)
        except json.JSONDecodeError:
            continue
        if not isinstance(entry, dict) or not isinstance(entry.get("service"), str):
            continue
        moment = okr_rules.parse_time(entry.get("ts"))
        if moment is None:
            continue
        service, event = entry["service"], entry.get("event")
        detail = str(entry.get("detail") or "")[:200]
        if event == "restart":
            restart = {"service": service, "started_at": iso(moment), "start_event": detail or "restart",
                       "ready_at": None, "end_event": None}
            open_by_service[service] = restart
            restarts.append(restart)
        elif event == "ready" and service in open_by_service:
            restart = open_by_service.pop(service)
            restart["ready_at"] = iso(moment)
            restart["end_event"] = detail or "ready"
    return restarts


def _days_since(now: datetime, days: int) -> str:
    return (now - timedelta(days=days)).strftime("%Y-%m-%d")


def github_job(client: github.GitHubClient, repos: list[str], label: str, max_runners: int, interval: float) -> Job:
    def collect(now: datetime, read: Read) -> list[dict[str, Any]]:
        since = _days_since(now, GITHUB_WINDOW_DAYS)
        days = okr_rules.window_days(now, GITHUB_WINDOW_DAYS)
        jobs: list[dict[str, Any]] = []
        runs: list[tuple[str, dict[str, Any]]] = []
        annotations: dict[Any, list[str] | None] = {}
        for repo in repos:
            for run in client.runs(repo, since):
                runs.append((repo, run))
                for job in client.jobs(repo, run["id"]):
                    jobs.append(job)
                    if okr_rules.needs_annotations(job, label):
                        annotations[job.get("id")] = client.annotations(repo, job["id"])
        ci_runs.remember(read, runs, client.pulls, now)
        return (okr_rules.pickup_rows(jobs, label, days)
                + okr_rules.peak_queue_rows(jobs, label, max_runners, now, days)
                + okr_rules.runner_success_rows(jobs, annotations, label, days)
                + okr_rules.minutes_share_rows(jobs, label, days)
                + ci_runs.rows(read, since, days, now))

    return Job(GITHUB_ACTIONS, interval, collect)


def _feed(connection: sqlite3.Connection, resource: str) -> list[dict[str, Any]]:
    rows = connection.execute("SELECT body FROM workbench_records WHERE resource = ? ORDER BY updated_at DESC LIMIT ?",
                              (resource, FEED_LIMIT)).fetchall()
    return [json.loads(row[0]) for row in rows]


def synced_through(connection: sqlite3.Connection) -> datetime | None:
    """Start of the last successful Workbench sync: every record changed before it is in Boardroom."""
    try:
        row = connection.execute("SELECT MAX(started_at) FROM sync_runs WHERE status = 'ok'").fetchone()
    except sqlite3.OperationalError:
        return None
    return okr_rules.parse_time(row[0]) if row else None


def workbench_feed_job(human: str | None, interval: float) -> Job:
    def collect(now: datetime, read: Read) -> list[dict[str, Any]]:
        days = okr_rules.window_days(now, FEED_WINDOW_DAYS)
        rows = okr_rules.auth_coverage_rows(read(lambda db: _feed(db, "auth_daily")), days)
        tasks = read(lambda db: _feed(db, "tasks"))
        events = read(lambda db: _feed(db, "task_events"))
        if human:
            rows += okr_rules.completion_rows(tasks, events, human, now, days)
        rows += okr_rules.policy_block_rows(tasks, events, human, read(synced_through), now, days)
        return rows

    return Job(WORKBENCH_FEED, interval, collect)


def restarts_job(log_path: str | None, interval: float) -> Job:
    def collect(now: datetime, read: Read) -> list[dict[str, Any]]:
        if log_path:
            found = restarts_from_log(Path(log_path).read_text(encoding="utf-8", errors="replace").splitlines())

            def store(db: sqlite3.Connection) -> None:
                with db:
                    for item in found:
                        _upsert_restart(db, item["service"], item["started_at"], item["start_event"],
                                        item["ready_at"], item["end_event"], "controller-log")

            read(store)
        since = iso(now - timedelta(days=RESTART_WINDOW_DAYS + 1))
        restarts = read(lambda db: [dict(row) for row in db.execute(
            "SELECT * FROM service_restarts WHERE started_at >= ?", (since,))])
        return okr_rules.recovery_rows(restarts, okr_rules.window_days(now, RESTART_WINDOW_DAYS))

    return Job(RESTARTS, interval, collect)


def process_review_job(human: str | None, interval: float, pull: Callable[[], Any] | None = None) -> Job:
    def collect(now: datetime, read: Read) -> list[dict[str, Any]]:
        return process_review.collect(now, read, human, _feed, synced_through, pull)

    return Job(process_review.JOB, interval, collect)


def jobs_from_environment(environ: dict[str, str], workbench_on: bool) -> list[Job]:
    interval = float(environ.get(INTERVAL_ENV, DEFAULT_INTERVAL))
    if not interval > 0:
        raise ValueError(f"{INTERVAL_ENV} must be a positive number of seconds")
    jobs = [restarts_job(environ.get(CONTROLLER_LOG_ENV) or None, interval)]
    client = github.client_from_environment(environ)
    if client is not None:
        repos = github.repos_from_environment(environ)
        label = environ.get(RUNNER_LABEL_ENV, "").strip()
        if not repos or not label:
            raise ValueError(f"{github.TOKEN_FILE_ENV} needs {github.REPOS_ENV} and {RUNNER_LABEL_ENV}")
        max_runners = int(environ.get(MAX_RUNNERS_ENV, DEFAULT_MAX_RUNNERS))
        jobs.append(github_job(client, repos, label, max_runners, interval))
    if workbench_on:
        jobs.append(workbench_feed_job(environ.get(HUMAN_ACTOR_ENV, "").strip() or None, interval))
    jobs.append(process_review_job(environ.get(HUMAN_ACTOR_ENV, "").strip() or None, interval,
                                   process_review.pull_from_environment(environ)))
    return jobs


def webhook_notifier(environ: dict[str, str]) -> Callable[[dict[str, Any]], None]:
    """Alerts always go to stderr; when a webhook URL file is set they are also POSTed there.

    The notifier raises when that POST fails, so the alert is not marked notified.
    """
    url_file = environ.get(ALERT_WEBHOOK_FILE_ENV)

    def notify(alert: dict[str, Any]) -> None:
        print(f"ALERT {alert['kind']}: {alert['message']}", file=sys.stderr)
        if not url_file:
            return
        url = Path(url_file).read_text(encoding="utf-8").strip()
        body = json.dumps({"text": f"Boardroom alert: {alert['message']}", **alert}).encode()
        request = urllib.request.Request(url, data=body, headers={"Content-Type": "application/json"},
                                         method="POST")
        urllib.request.urlopen(request, timeout=10).close()

    return notify


class CollectorScheduler:
    """Runs due jobs on one daemon thread; another checks for missed runs and runs the other alert checks."""

    def __init__(
        self,
        connection: sqlite3.Connection,
        lock: threading.Lock,
        jobs: list[Job],
        notify: Callable[[dict[str, Any]], None],
        tick: float = WATCH_EVERY_SECONDS,
        clock: Callable[[], datetime] | None = None,
        other_checks: tuple[Callable[[sqlite3.Connection, datetime], list[dict[str, Any]]], ...] = (),
    ) -> None:
        self.connection = connection
        self.lock = lock
        self.jobs = jobs
        self.notify = notify
        self.tick = tick
        self.clock = clock or (lambda: datetime.now(timezone.utc))
        self.checks = (self._missed_runs, *other_checks)
        self._stop = threading.Event()
        with lock:
            register(connection, jobs, self.clock())
        self._threads = [threading.Thread(target=self._run_jobs, name="okr-collectors", daemon=True),
                         threading.Thread(target=self._watch, name="okr-collector-watch", daemon=True)]

    def start(self) -> None:
        for thread in self._threads:
            thread.start()

    def stop(self, timeout: float | None = None) -> None:
        self._stop.set()
        for thread in self._threads:
            if thread.ident is not None:
                thread.join(timeout)

    def _run_jobs(self) -> None:
        while not self._stop.is_set():
            for job in self.jobs:
                if self._stop.is_set():
                    return
                with self.lock:
                    ready = due(self.connection, job, self.clock())
                if ready:
                    result = run_job(self.connection, self.lock, job, self.clock)
                    if result["status"] != "ok":
                        print(f"collector {job.name} failed: {result['error']}", file=sys.stderr)
            self._stop.wait(self.tick)

    def _watch(self) -> None:
        while not self._stop.wait(self.tick):
            self.check()

    def _missed_runs(self, connection: sqlite3.Connection, now: datetime) -> list[dict[str, Any]]:
        return check_missed(connection, now, {job.name for job in self.jobs})

    def check(self) -> list[dict[str, Any]]:
        raised: list[dict[str, Any]] = []
        for check in self.checks:
            try:
                with self.lock:
                    raised.extend(check(self.connection, self.clock()))
            except Exception as error:
                print(f"collector watch failed: {type(error).__name__}", file=sys.stderr)
        self._post_alerts()
        return raised

    def _post_alerts(self) -> None:
        """Post every open alert not yet notified. Only this thread posts, so none is sent twice at once."""
        with self.lock:
            pending = unnotified_alerts(self.connection)
        for alert in pending:
            if self._stop.is_set():
                return
            try:
                self.notify(alert)
            except Exception as error:
                # Only the type and status: the message of a URL error can hold the webhook address.
                reason = type(error).__name__
                if isinstance(error, urllib.error.HTTPError):
                    reason += f" {error.code}"
                log.error("alert %s (%s for %s) was not posted, will retry: %s",
                          alert["id"], alert["kind"], alert["job"], reason)
                continue
            with self.lock:
                mark_notified(self.connection, alert["id"], self.clock())
