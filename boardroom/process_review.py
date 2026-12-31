"""Process-review OKRs (process review #10): audit-finding resolution and recurrence, plus six baselines.

Audit findings come from Bullpen's self-audit (BULLPEN-262). Bullpen keeps the findings and their reports in Workbench;
Boardroom stores only what the aggregate series need: finding ids, categories, states, dates, report ids and evidence
ids. Titles are never stored. The intake is idempotent: posting the same view again changes nothing.

The baselines are computed from records Boardroom already has (synced Workbench tasks, task events and usage, and the
service restarts table). Two have no source Boardroom can read; their series exist and say which input is missing.
Every value carries its rule, counts and denominator in the detail. See docs/process-okrs.md.
"""

from __future__ import annotations

import json
import re
import sqlite3
import statistics
import urllib.request
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Iterable

from boardroom import okr_rules
from boardroom.store import MAX_INTEGER, InvalidInput

JOB = "process_review"
WINDOW_DAYS = 30
TREND_DAYS = 30
TARGET_AFTER_KNOWN_DAYS = 14
FINDINGS_TRACKED_SINCE = "2026-12-22"
BULLPEN_VIEW_LIMIT = 100
MAX_FINDINGS = 1000
NOT_REFRESHED = "not_refreshed"
SKIPPED = "skipped_records"
BULLPEN_URL_ENV = "BOARDROOM_BULLPEN_URL"
BULLPEN_TOKEN_FILE_ENV = "BOARDROOM_BULLPEN_TOKEN_FILE"
FINDINGS_PATH = "/api/audit-findings"
FINDING_ID = re.compile(r"^AF-[0-9a-f]{10}$")
SHORT_TEXT = re.compile(r"^[A-Za-z0-9_.:/#-]{1,128}$")
STATES = ("new", "open", "waiting", "handled", "resolved", "reopened")
RESOLVED = "resolved"
REOPENED = "reopened"

RESOLUTION_HOURS = "audit_finding_resolution_hours_median"
RECURRENCES = "audit_finding_recurrences"
REOPENS = "audit_finding_reopens"
OPEN_FINDINGS = "audit_findings_open"
RECURRENCE_PCT = "audit_finding_recurrence_pct_30d"
UNCHANGED_RETRIES = "unchanged_blocker_retries"
UNAUTHORIZED_ACTIONS = "unauthorized_sensitive_actions"
DUPLICATE_INFRA = "duplicate_infra_requests"
WORLD_RECOVERY = "world_auto_recovery_pct"
USAGE_COVERAGE = "usage_coverage_pct"
RELEASE_DELAYS = "unrelated_release_delays"
FINDING_METRICS = (RESOLUTION_HOURS, RECURRENCES, REOPENS, OPEN_FINDINGS, RECURRENCE_PCT)
BASELINE_METRICS = (UNCHANGED_RETRIES, UNAUTHORIZED_ACTIONS, DUPLICATE_INFRA, WORLD_RECOVERY, USAGE_COVERAGE,
                    RELEASE_DELAYS)
METRICS = FINDING_METRICS + BASELINE_METRICS

RESOLUTION_RULE = (
    "Verified resolution time of a Bullpen self-audit finding: from the report that first saw it (or the report that "
    "reopened it) to the report whose verified fix resolved it, in hours. Only a verified fix resolves (Bullpen's "
    "rule); a report that sees a resolved finding again with old evidence does not resolve it twice. Daily median by "
    "the UTC day of the resolving report."
)
RECURRENCE_RULE = (
    "A recurrence is a later report of a finding that cites evidence no earlier report of it cited. A daily and a "
    "weekly report whose windows overlap and cite the same evidence are one occurrence, not a recurrence (counted as "
    "overlapping_reports). Daily count by the UTC day of the report."
)
REOPEN_RULE = "Reports that reopened a resolved finding (evidence dated after its fix was verified), by UTC day."
OPEN_RULE = "Findings not resolved at the end of the UTC day (new, open, waiting, handled or reopened), replayed from reports."
RECURRENCE_PCT_RULE = (
    "Of the findings reported in the 30 days to this day, the share that recurred or reopened in those 30 days. "
    "Denominator: distinct findings with a report in the window."
)
UNCHANGED_RETRIES_RULE = (
    "An agent retry is a claim or resumed claim of a task by an agent after the task was blocked. It is an "
    "unchanged-blocker retry when the run it starts ends blocked again with the same blocker reason (lowercased, "
    "numbers and ids removed). Daily count by the UTC day of the retry; retries_after_block is the denominator."
)
UNAUTHORIZED_RULE = (
    "Sensitive actions (deploys, token mints and revocations, approvals, secret reads) taken without the approval "
    "they need. No source Boardroom can read records them yet."
)
DUPLICATE_INFRA_RULE = (
    "An infra request is a Workbench task labelled infra. It is a duplicate when another infra task with the same "
    "title (lowercased, punctuation and numbers removed) was created earlier and was not done or cancelled when this "
    "one was created. Daily count by the UTC day of creation; infra_requests is the denominator."
)
WORLD_RECOVERY_RULE = (
    "Of World restarts (service restarts whose service name starts with world), the share that reached ready with no "
    "manual step (end_event does not mention manual, human or by hand), by the UTC day of the restart. Restarts not "
    "ready yet are counted as pending and left out of the denominator."
)
USAGE_COVERAGE_RULE = (
    "Of agent runs (claim or resumed claim events by an agent), the share whose task has a synced Workbench usage "
    "record on the same UTC day as the run started. Daily by the UTC day the run started."
)
RELEASE_DELAYS_RULE = (
    "Releases held back by work unrelated to them (a hold for another ticket's run or release). No source Boardroom "
    "can read records release holds yet."
)
MISSING_INPUTS = {
    UNAUTHORIZED_ACTIONS: "a sensitive-action log with the approval each action had (Bullpen or Keg), synced into "
                          "Boardroom",
    RELEASE_DELAYS: "Bullpen's release-hold events (which release waited, for which ticket, how long), synced into "
                    "Boardroom",
}

PROCESS_SCHEMA = """
CREATE TABLE IF NOT EXISTS audit_findings (
    id TEXT PRIMARY KEY,
    category TEXT NOT NULL,
    state TEXT NOT NULL,
    first_seen TEXT,
    last_seen TEXT,
    resolved_at TEXT,
    reports INTEGER,
    recurrences INTEGER,
    reopens INTEGER,
    received_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS audit_finding_reports (
    finding_id TEXT NOT NULL,
    doc_id TEXT NOT NULL,
    state TEXT NOT NULL,
    observed_at TEXT NOT NULL,
    cadence TEXT,
    window_start TEXT,
    window_end TEXT,
    PRIMARY KEY (finding_id, doc_id, state, observed_at)
);
CREATE TABLE IF NOT EXISTS audit_finding_evidence (
    finding_id TEXT NOT NULL,
    doc_id TEXT NOT NULL,
    role TEXT NOT NULL,
    kind TEXT NOT NULL,
    ref TEXT NOT NULL,
    at TEXT,
    PRIMARY KEY (finding_id, doc_id, role, kind, ref)
);
CREATE TABLE IF NOT EXISTS audit_intakes (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    received_at TEXT NOT NULL,
    findings INTEGER NOT NULL,
    recorded_by TEXT NOT NULL
);
"""


def ensure_process_schema(connection: sqlite3.Connection) -> None:
    connection.executescript(PROCESS_SCHEMA)
    connection.commit()


def _iso(moment: datetime) -> str:
    return moment.astimezone(timezone.utc).isoformat(timespec="seconds").replace("+00:00", "Z")


def _time(value: Any, name: str, required: bool = True) -> str | None:
    if value is None and not required:
        return None
    moment = okr_rules.parse_time(value)
    if moment is None:
        raise InvalidInput(f"{name} must be an ISO-8601 time")
    return _iso(moment)


def _short(value: Any, name: str) -> str:
    if not isinstance(value, str) or not SHORT_TEXT.match(value):
        raise InvalidInput(f"{name} must be 1-128 letters, digits or . _ : / # -")
    return value


def _count(value: Any, name: str) -> int | None:
    if not isinstance(value, int) or isinstance(value, bool) or value < 0:
        return None
    if value > MAX_INTEGER:
        raise InvalidInput(f"{name} is too large")
    return value


def _unknown_state(state: Any) -> bool:
    """A state Bullpen names that Boardroom does not list. A missing or non-text state is malformed, not unknown."""
    return isinstance(state, str) and state != "" and state not in STATES


def _finding(raw: Any) -> tuple[dict[str, Any] | None, int]:
    """The finding to store and how many of its records were skipped for an unknown state.

    An unknown finding state skips the whole finding (None); an unknown history state skips only that entry.
    """
    if not isinstance(raw, dict) or not isinstance(raw.get("id"), str) or not FINDING_ID.match(raw["id"]):
        raise InvalidInput("each finding needs an id like AF-0123456789")
    if _unknown_state(raw.get("state")):
        return None, 1
    if raw.get("state") not in STATES:
        raise InvalidInput(f"finding {raw['id']}: state must be one of {', '.join(STATES)}")
    reports = []
    skipped = 0
    for entry in raw.get("history") or []:
        if isinstance(entry, dict) and _unknown_state(entry.get("state")):
            skipped += 1
            continue
        if not isinstance(entry, dict) or entry.get("state") not in STATES:
            raise InvalidInput(f"finding {raw['id']}: each history entry needs a docId, observedAt and state")
        reports.append({"doc_id": _short(entry.get("docId"), "docId"), "state": entry["state"],
                        "observed_at": _time(entry.get("observedAt"), "observedAt"),
                        "cadence": entry.get("cadence") if isinstance(entry.get("cadence"), str) else None,
                        "window_start": _time(entry.get("windowStart"), "windowStart", False),
                        "window_end": _time(entry.get("windowEnd"), "windowEnd", False)})
    evidence = []
    for entry in raw.get("evidence") or []:
        if not isinstance(entry, dict) or entry.get("role") not in ("observed", "verified"):
            raise InvalidInput(f"finding {raw['id']}: each evidence entry needs a docId, role, kind and ref")
        evidence.append({"doc_id": _short(entry.get("docId"), "docId"), "role": entry["role"],
                         "kind": _short(entry.get("kind"), "kind"), "ref": _short(entry.get("ref"), "ref"),
                         "at": _time(entry.get("at"), "at", False)})
    item = {"id": raw["id"], "category": _short(raw.get("category"), "category"), "state": raw["state"],
            "first_seen": _time(raw.get("firstSeen"), "firstSeen", False),
            "last_seen": _time(raw.get("lastSeen"), "lastSeen", False),
            "resolved_at": _time(raw.get("resolvedAt"), "resolvedAt", False),
            "reports": _count(raw.get("reports"), f"finding {raw['id']}: reports"),
            "recurrences": _count(raw.get("recurrences"), f"finding {raw['id']}: recurrences"),
            "reopens": _count(raw.get("reopens"), f"finding {raw['id']}: reopens"),
            "history": reports, "evidence": evidence}
    return item, skipped


def ingest_findings(connection: sqlite3.Connection, body: Any, participant: str,
                    now: datetime | None = None) -> dict[str, Any]:
    """Store Bullpen's GET /api/audit-findings view (or a batch of its findings). Titles are dropped.

    Findings and history entries with an unknown state are left out and counted in "skipped"; the rest is stored.
    """
    if not isinstance(body, dict) or not isinstance(body.get("findings"), list):
        raise InvalidInput('body must be {"findings": [...]}, as Bullpen\'s /api/audit-findings returns')
    if len(body["findings"]) > MAX_FINDINGS:
        raise InvalidInput(f"at most {MAX_FINDINGS} findings per post")
    parsed = [_finding(raw) for raw in body["findings"]]
    findings = [item for item, _ in parsed if item is not None]
    skipped = sum(count for _, count in parsed)
    stamp = _iso(now or datetime.now(timezone.utc))
    added = {"reports": 0, "evidence": 0}
    with connection:
        for item in findings:
            connection.execute(
                "INSERT INTO audit_findings (id, category, state, first_seen, last_seen, resolved_at, reports, "
                "recurrences, reopens, received_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?) ON CONFLICT (id) DO UPDATE "
                "SET category = excluded.category, state = excluded.state, first_seen = excluded.first_seen, "
                "last_seen = excluded.last_seen, resolved_at = excluded.resolved_at, reports = excluded.reports, "
                "recurrences = excluded.recurrences, reopens = excluded.reopens, received_at = excluded.received_at",
                (item["id"], item["category"], item["state"], item["first_seen"], item["last_seen"],
                 item["resolved_at"], item["reports"], item["recurrences"], item["reopens"], stamp))
            for report in item["history"]:
                added["reports"] += connection.execute(
                    "INSERT OR IGNORE INTO audit_finding_reports (finding_id, doc_id, state, observed_at, cadence, "
                    "window_start, window_end) VALUES (?, ?, ?, ?, ?, ?, ?)",
                    (item["id"], report["doc_id"], report["state"], report["observed_at"], report["cadence"],
                     report["window_start"], report["window_end"])).rowcount
            for proof in item["evidence"]:
                added["evidence"] += connection.execute(
                    "INSERT OR IGNORE INTO audit_finding_evidence (finding_id, doc_id, role, kind, ref, at) "
                    "VALUES (?, ?, ?, ?, ?, ?)",
                    (item["id"], proof["doc_id"], proof["role"], proof["kind"], proof["ref"], proof["at"])).rowcount
        connection.execute("INSERT INTO audit_intakes (received_at, findings, recorded_by) VALUES (?, ?, ?)",
                           (stamp, len(findings), participant))
    return {"findings": len(findings), "new_reports": added["reports"], "new_evidence": added["evidence"],
            "skipped": skipped, "received_at": stamp}


def fetch_bullpen_findings(base_url: str, token_file: str | None) -> Any:
    headers = {"Accept": "application/json"}
    if token_file:
        headers["Authorization"] = "Bearer " + Path(token_file).read_text(encoding="utf-8").strip()
    request = urllib.request.Request(base_url.rstrip("/") + FINDINGS_PATH, headers=headers)
    with urllib.request.urlopen(request, timeout=30) as response:
        return json.loads(response.read())


def load_findings(connection: sqlite3.Connection) -> dict[str, Any]:
    findings = {row["id"]: {**dict(row), "history": [], "evidence": []}
                for row in connection.execute("SELECT * FROM audit_findings ORDER BY id")}
    for row in connection.execute("SELECT * FROM audit_finding_reports ORDER BY observed_at, doc_id"):
        if row["finding_id"] in findings:
            findings[row["finding_id"]]["history"].append(dict(row))
    for row in connection.execute("SELECT * FROM audit_finding_evidence ORDER BY doc_id, kind, ref"):
        if row["finding_id"] in findings:
            findings[row["finding_id"]]["evidence"].append(dict(row))
    last = connection.execute("SELECT MAX(received_at), COUNT(*) FROM audit_intakes").fetchone()
    return {"findings": list(findings.values()), "received_through": okr_rules.parse_time(last[0]),
            "intakes": last[1]}


def _day(value: str) -> str:
    return okr_rules.day_of(okr_rules.parse_time(value))


def finding_timeline(finding: dict[str, Any]) -> dict[str, Any]:
    """Resolutions (day, hours), recurrences and reopens (days), overlaps, and open intervals of one finding."""
    history = sorted(finding["history"], key=lambda entry: (entry["observed_at"], entry["state"] != RESOLVED))
    history_missing = not history
    if history_missing and finding.get("first_seen"):
        history = [{"doc_id": "", "state": "new", "observed_at": finding["first_seen"]}]
        if finding["state"] == RESOLVED and finding.get("resolved_at"):
            history.append({"doc_id": "", "state": RESOLVED, "observed_at": finding["resolved_at"]})
    resolutions, reopens, intervals = [], [], []
    opened: datetime | None = None
    for entry in history:
        moment = okr_rules.parse_time(entry["observed_at"])
        if entry["state"] == RESOLVED:
            if opened is not None:
                resolutions.append((okr_rules.day_of(moment), (moment - opened).total_seconds() / 3600))
                intervals.append((opened, moment))
                opened = None
        elif opened is None:
            if entry["state"] == REOPENED or intervals:
                reopens.append(okr_rules.day_of(moment))
            opened = moment
    if opened is not None:
        intervals.append((opened, None))
    first_report: dict[str, str] = {}
    for entry in history:
        if entry["doc_id"]:
            first_report.setdefault(entry["doc_id"], entry["observed_at"])
    cited: dict[str, set[tuple[str, str]]] = {}
    for proof in finding["evidence"]:
        if proof["role"] == "observed":
            cited.setdefault(proof["doc_id"], set()).add((proof["kind"], proof["ref"]))
    seen: set[tuple[str, str]] = set()
    recurrences, overlaps = [], []
    for doc_id, observed_at in sorted(first_report.items(), key=lambda item: (item[1], item[0])):
        evidence = cited.get(doc_id, set())
        if seen:
            (recurrences if evidence - seen else overlaps).append(_day(observed_at))
        seen |= evidence
    return {"resolutions": resolutions, "reopens": reopens, "recurrences": recurrences, "overlaps": overlaps,
            "intervals": intervals, "history_missing": history_missing,
            "undated_evidence": sum(proof["at"] is None for proof in finding["evidence"]),
            "reported_days": sorted({_day(observed_at) for observed_at in first_report.values()})}


def _coverage(day: str, received_through: datetime | None) -> tuple[str | None, bool]:
    starts = datetime.fromisoformat(day).replace(tzinfo=timezone.utc)
    if day < FINDINGS_TRACKED_SINCE:
        return "before Bullpen tracked audit findings", False
    if received_through is None or received_through <= starts:
        return "no Bullpen audit-finding intake covers this day", False
    return None, received_through < starts + okr_rules.DAY


def finding_rows(data: dict[str, Any], days: list[str]) -> list[dict[str, Any]]:
    findings = data["findings"]
    timelines = [(finding, finding_timeline(finding)) for finding in findings]
    common = {"findings_known": len(findings), "view_limit_reached": len(findings) >= BULLPEN_VIEW_LIMIT,
              "history_missing": sum(t["history_missing"] for _, t in timelines),
              "undated_evidence": sum(t["undated_evidence"] for _, t in timelines),
              "bullpen_recurrences": sum(f["recurrences"] or 0 for f in findings),
              "bullpen_reopens": sum(f["reopens"] or 0 for f in findings),
              "received_through": None if data["received_through"] is None else _iso(data["received_through"])}
    rows = []
    for day in days:
        missing, partial = _coverage(day, data["received_through"])
        detail = {**common, "evidence": "ok" if missing is None else "unknown: " + missing, "partial_day": partial}
        hours = [h for _, t in timelines for d, h in t["resolutions"] if d == day]
        recurred = sum(t["recurrences"].count(day) for _, t in timelines)
        overlapping = sum(t["overlaps"].count(day) for _, t in timelines)
        reopened = sum(t["reopens"].count(day) for _, t in timelines)
        ends = datetime.fromisoformat(day).replace(tzinfo=timezone.utc) + okr_rules.DAY
        open_now = sum(any(start < ends and (stop is None or stop >= ends) for start, stop in t["intervals"])
                       for _, t in timelines)
        first = (datetime.fromisoformat(day) - timedelta(days=TREND_DAYS - 1)).date().isoformat()
        in_window = [t for _, t in timelines if any(first <= d <= day for d in t["reported_days"])]
        repeated = [t for t in in_window if any(first <= d <= day for d in t["recurrences"] + t["reopens"])]
        known = missing is None
        rows += [
            okr_rules._row(day, RESOLUTION_HOURS, round(statistics.median(hours), 2) if known and hours else None,
                           {**detail, "resolved": len(hours), "rule": RESOLUTION_RULE}),
            okr_rules._row(day, RECURRENCES, recurred if known else None,
                           {**detail, "recurrences": recurred, "overlapping_reports": overlapping,
                            "rule": RECURRENCE_RULE}),
            okr_rules._row(day, REOPENS, reopened if known else None, {**detail, "rule": REOPEN_RULE}),
            okr_rules._row(day, OPEN_FINDINGS, open_now if known else None, {**detail, "rule": OPEN_RULE}),
            okr_rules._row(day, RECURRENCE_PCT,
                           round(100 * len(repeated) / len(in_window), 1) if known and in_window else None,
                           {**detail, "findings_in_window": len(in_window), "recurred_or_reopened": len(repeated),
                            "from": first, "to": day, "rule": RECURRENCE_PCT_RULE}),
        ]
    return rows


def _workbench_gap(day: str, synced_through: datetime | None) -> tuple[str | None, bool]:
    starts = datetime.fromisoformat(day).replace(tzinfo=timezone.utc)
    if synced_through is None or synced_through <= starts:
        return "no successful Workbench sync covers this day", False
    return None, synced_through < starts + okr_rules.DAY


def normalise(text: str | None) -> str:
    plain = re.sub(r"[0-9a-f]{7,}|\d+", " ", (text or "").lower())
    return re.sub(r"[^a-z]+", " ", plain).strip()


def _block_moves(timeline: list[dict[str, Any]], human: str | None) -> list[tuple[int, str | None]]:
    moves = []
    for index, event in enumerate(timeline):
        changes = okr_rules._json(event.get("body")) if event.get("kind") == "updated" else None
        if isinstance(changes, dict) and changes.get("status") == "blocked" and event.get("actor") not in (None, human):
            moves.append((index, normalise(okr_rules.blocker_reason(changes.get("blocker"))) or None))
    return moves


def retry_rows(events: Iterable[dict[str, Any]], human: str | None, synced_through: datetime | None,
               days: list[str]) -> list[dict[str, Any]]:
    tally = {day: {"retries_after_block": 0, "unchanged": 0, "changed": 0, "not_blocked_again": 0,
                   "reason_unknown": 0} for day in days}
    for timeline in okr_rules._ordered(events).values():
        blocks = _block_moves(timeline, human)
        for index, event in enumerate(timeline):
            if event.get("kind") not in okr_rules.CLAIM_STARTS or event.get("actor") in (None, human):
                continue
            before = [reason for at, reason in blocks if at < index]
            if not before:
                continue
            day = okr_rules.day_of(okr_rules.parse_time(event["created_at"]))
            if day not in tally:
                continue
            counts = tally[day]
            counts["retries_after_block"] += 1
            later_claims = [at for at, other in enumerate(timeline) if at > index
                            and other.get("kind") in okr_rules.CLAIM_STARTS and other.get("actor") not in (None, human)]
            run_end = later_claims[0] if later_claims else len(timeline)
            after = [reason for at, reason in blocks if index < at < run_end]
            if not after:
                counts["not_blocked_again"] += 1
            elif before[-1] is None or after[0] is None:
                counts["reason_unknown"] += 1
            else:
                counts["unchanged" if after[0] == before[-1] else "changed"] += 1
    rows = []
    for day in days:
        missing, partial = _workbench_gap(day, synced_through)
        rows.append(okr_rules._row(day, UNCHANGED_RETRIES, tally[day]["unchanged"] if missing is None else None,
                                   {**tally[day], "evidence": "ok" if missing is None else "unknown: " + missing,
                                    "partial_day": partial, "rule": UNCHANGED_RETRIES_RULE}))
    return rows


def _labels(task: dict[str, Any]) -> list[str]:
    labels = task.get("labels")
    if isinstance(labels, str):
        labels = labels.split(",")
    return [str(label).strip().lower() for label in labels or []]


CLOSED = ("done", "cancelled", "canceled")


def duplicate_infra_rows(tasks: Iterable[dict[str, Any]], synced_through: datetime | None,
                         days: list[str]) -> list[dict[str, Any]]:
    infra = sorted((task for task in tasks if "infra" in _labels(task) and okr_rules.parse_time(task.get("created_at"))),
                   key=lambda task: (okr_rules.parse_time(task["created_at"]), str(task.get("id"))))
    tally = {day: {"infra_requests": 0, "duplicates": 0, "untitled": 0} for day in days}
    for position, task in enumerate(infra):
        created = okr_rules.parse_time(task["created_at"])
        counts = tally.get(okr_rules.day_of(created))
        if counts is None:
            continue
        counts["infra_requests"] += 1
        title = normalise(task.get("title"))
        if not title:
            counts["untitled"] += 1
            continue
        for earlier in infra[:position]:
            closed = okr_rules.parse_time(earlier.get("completed_at"))
            still_open = earlier.get("status") not in CLOSED or (closed is not None and closed > created)
            if normalise(earlier.get("title")) == title and still_open:
                counts["duplicates"] += 1
                break
    rows = []
    for day in days:
        missing, partial = _workbench_gap(day, synced_through)
        rows.append(okr_rules._row(day, DUPLICATE_INFRA, tally[day]["duplicates"] if missing is None else None,
                                   {**tally[day], "evidence": "ok" if missing is None else "unknown: " + missing,
                                    "partial_day": partial, "rule": DUPLICATE_INFRA_RULE}))
    return rows


def usage_coverage_rows(events: Iterable[dict[str, Any]], usage: Iterable[dict[str, Any]], human: str | None,
                        synced_through: datetime | None, days: list[str]) -> list[dict[str, Any]]:
    used: set[tuple[str, str]] = set()
    for record in usage:
        moment = okr_rules.parse_time(record.get("created_at") or record.get("day") or record.get("updated_at"))
        if moment is not None and record.get("task_id") is not None:
            used.add((str(record["task_id"]), okr_rules.day_of(moment)))
    tally = {day: {"runs": 0, "runs_with_usage": 0} for day in days}
    for event in events:
        moment = okr_rules.parse_time(event.get("created_at"))
        if moment is None or event.get("kind") not in okr_rules.CLAIM_STARTS or event.get("actor") in (None, human):
            continue
        counts = tally.get(okr_rules.day_of(moment))
        if counts is not None:
            counts["runs"] += 1
            counts["runs_with_usage"] += (str(event.get("task_id")), okr_rules.day_of(moment)) in used
    rows = []
    for day in days:
        missing, partial = _workbench_gap(day, synced_through)
        counts = tally[day]
        value = round(100 * counts["runs_with_usage"] / counts["runs"], 1) if missing is None and counts["runs"] else None
        rows.append(okr_rules._row(day, USAGE_COVERAGE, value,
                                   {**counts, "evidence": "ok" if missing is None else "unknown: " + missing,
                                    "partial_day": partial, "rule": USAGE_COVERAGE_RULE}))
    return rows


MANUAL = re.compile(r"manual|human|by hand", re.IGNORECASE)


def world_recovery_rows(restarts: Iterable[dict[str, Any]], days: list[str]) -> list[dict[str, Any]]:
    tally = {day: {"world_restarts": 0, "automatic": 0, "manual": 0, "pending": 0} for day in days}
    for restart in restarts:
        moment = okr_rules.parse_time(restart.get("started_at"))
        if moment is None or not str(restart.get("service", "")).lower().startswith("world"):
            continue
        counts = tally.get(okr_rules.day_of(moment))
        if counts is None:
            continue
        counts["world_restarts"] += 1
        if restart.get("ready_at") is None:
            counts["pending"] += 1
        elif MANUAL.search(str(restart.get("end_event") or "")):
            counts["manual"] += 1
        else:
            counts["automatic"] += 1
    rows = []
    for day in days:
        counts = tally[day]
        done = counts["automatic"] + counts["manual"]
        rows.append(okr_rules._row(day, WORLD_RECOVERY, round(100 * counts["automatic"] / done, 1) if done else None,
                                   {**counts, "evidence": "ok" if done else "unknown: no World restart recorded",
                                    "rule": WORLD_RECOVERY_RULE}))
    return rows


def missing_input_rows(days: list[str]) -> list[dict[str, Any]]:
    rules = {UNAUTHORIZED_ACTIONS: UNAUTHORIZED_RULE, RELEASE_DELAYS: RELEASE_DELAYS_RULE}
    return [okr_rules._row(day, metric, None, {"evidence": "unknown: missing input", "needs": MISSING_INPUTS[metric],
                                               "rule": rules[metric]})
            for metric in (UNAUTHORIZED_ACTIONS, RELEASE_DELAYS) for day in days]


def collect(now: datetime, read: Any, human: str | None, feed: Any, synced: Any,
            pull: Any = None) -> list[dict[str, Any]]:
    """The process_review job: pull Bullpen's findings when configured, then re-state the 30-day window.

    A failed pull does not stop the run: every series is computed from stored data, the finding rows are marked not
    refreshed, and PartialRun carries the rows and the failure so the run is recorded as failed.
    """
    failure = None
    skipped = 0
    if pull is not None:
        try:
            view = pull()
            skipped = read(lambda db: ingest_findings(db, view, "collector:" + JOB, now))["skipped"]
        except Exception as error:
            failure = error
    days = okr_rules.window_days(now, WINDOW_DAYS)
    findings = read(load_findings)
    tasks = read(lambda db: feed(db, "tasks"))
    events = read(lambda db: feed(db, "task_events"))
    usage = read(lambda db: feed(db, "usage"))
    through = read(synced)
    since = (now - timedelta(days=WINDOW_DAYS + 1)).isoformat()
    restarts = read(lambda db: [dict(row) for row in db.execute(
        "SELECT * FROM service_restarts WHERE started_at >= ?", (since,))])
    found = finding_rows(findings, days)
    if skipped:
        for row in found:
            row["detail"][SKIPPED] = skipped
    if failure is not None:
        # The type only: an error's text can quote what was sent or received, and row details are widely readable.
        reason = f"Bullpen findings fetch failed ({type(failure).__name__})"
        for row in found:
            row["detail"][NOT_REFRESHED] = reason
    rows = (found + retry_rows(events, human, through, days) + duplicate_infra_rows(tasks, through, days)
            + usage_coverage_rows(events, usage, human, through, days) + world_recovery_rows(restarts, days)
            + missing_input_rows(days))
    if failure is not None:
        raise okr_rules.PartialRun(rows, failure)
    return rows


def baselines(connection: sqlite3.Connection, labels: dict[str, tuple[str, str, str]],
              now: datetime | None = None) -> dict[str, Any]:
    """Each process series' baseline over the last 30 days, before any target is recommended."""
    now = now or datetime.now(timezone.utc)
    days = okr_rules.window_days(now, TREND_DAYS)
    series = []
    for metric in METRICS:
        rows = connection.execute("SELECT day, value, detail FROM metric_values WHERE metric = ? AND day >= ? "
                                  "AND day <= ? ORDER BY day", (metric, days[0], days[-1])).fetchall()
        known = [row["value"] for row in rows if row["value"] is not None]
        label, unit, direction = labels.get(metric, (metric, "", ""))
        entry = {"metric": metric, "label": label, "unit": unit, "better": direction, "from": days[0],
                 "to": days[-1], "known_days": len(known), "days": len(days),
                 "baseline_mean": round(statistics.fmean(known), 2) if known else None,
                 "baseline_median": round(statistics.median(known), 2) if known else None,
                 "latest": known[-1] if known else None,
                 "trend": [{"day": row["day"], "value": row["value"]} for row in rows]}
        latest = json.loads(rows[-1]["detail"]) if rows else {}
        for key in (NOT_REFRESHED, SKIPPED):
            if latest.get(key):
                entry[key] = latest[key]
        if metric in MISSING_INPUTS:
            entry["missing_input"] = MISSING_INPUTS[metric]
        if len(known) >= TARGET_AFTER_KNOWN_DAYS:
            entry["target"] = "baseline ready: a target can be proposed from it"
        else:
            entry["target"] = (f"no target yet: {len(known)} of {TARGET_AFTER_KNOWN_DAYS} known days needed before "
                               "one is recommended")
        series.append(entry)
    counts = dict.fromkeys(STATES, 0)
    for row in connection.execute("SELECT state, COUNT(*) AS n FROM audit_findings GROUP BY state"):
        counts[row["state"]] = row["n"]
    last = connection.execute("SELECT MAX(received_at) FROM audit_intakes").fetchone()[0]
    return {"series": series, "findings_by_state": counts, "findings_received_through": last}


def pull_from_environment(environ: dict[str, str]) -> Any:
    url = environ.get(BULLPEN_URL_ENV, "").strip()
    if not url:
        return None
    token_file = environ.get(BULLPEN_TOKEN_FILE_ENV) or None
    return lambda: fetch_bullpen_findings(url, token_file)
