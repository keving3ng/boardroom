"""Process-review OKRs: audit-finding resolution and recurrence from Bullpen's view, and the six baselines."""

import json
import threading
import unittest
import urllib.error
from datetime import datetime, timezone

from boardroom import collectors, process_review as pr, store, sync, tokens
from test_server import ServerCase

NOW = datetime(2026, 12, 26, 12, 0, tzinfo=timezone.utc)
DAYS = ["2026-12-21", "2026-12-22", "2026-12-23", "2026-12-24", "2026-12-25", "2026-12-26"]
FIRST = "AF-0000000001"
SECOND = "AF-0000000002"


def open_db():
    connection = store.open_store(":memory:")
    sync.ensure_sync_schema(connection)
    collectors.ensure_collector_schema(connection)
    pr.ensure_process_schema(connection)
    return connection


def report(doc, at, state, cadence="daily"):
    return {"docId": doc, "cadence": cadence, "windowStart": "2026-12-20T00:00:00Z", "windowEnd": at,
            "observedAt": at, "state": state}


def proof(doc, ref, role="observed", at="2026-12-22T01:00:00Z"):
    return {"docId": doc, "role": role, "kind": "event", "ref": ref, "at": at}


def finding(fid, state, history, evidence, **extra):
    return {"id": fid, "category": "retry", "title": "Kevin's secret title", "state": state,
            "firstSeen": history[0]["observedAt"] if history else None, "lastSeen": None, "resolvedAt": None,
            "reports": len(history), "recurrences": 0, "reopens": 0, "history": history, "evidence": evidence,
            **extra}


def by(rows, metric):
    return {row["day"]: row for row in rows if row["metric"] == metric}


OVERLAP = finding(FIRST, "open", [
    report("DOC-D1", "2026-12-22T06:00:00Z", "new"),
    report("DOC-W1", "2026-12-22T07:00:00Z", "open", "weekly"),
    report("DOC-D2", "2026-12-23T06:00:00Z", "open"),
], [proof("DOC-D1", "e1"), proof("DOC-W1", "e1"), proof("DOC-D2", "e1"), proof("DOC-D2", "e2", at=None)])

REOPENED = finding(SECOND, "resolved", [
    report("DOC-D1", "2026-12-22T06:00:00Z", "new"),
    report("DOC-D3", "2026-12-23T18:00:00Z", "resolved"),
    report("DOC-W2", "2026-12-23T20:00:00Z", "resolved", "weekly"),
    report("DOC-D4", "2026-12-24T06:00:00Z", "reopened"),
    report("DOC-D5", "2026-12-25T06:00:00Z", "resolved"),
], [proof("DOC-D1", "e3"), proof("DOC-W2", "e3"), proof("DOC-D4", "e4"), proof("DOC-D3", "e5", "verified")])


class FindingRulesTest(unittest.TestCase):
    def setUp(self):
        self.db = open_db()

    def rows(self, findings, received=NOW):
        pr.ingest_findings(self.db, {"findings": findings}, "bullpen", received)
        return pr.finding_rows(pr.load_findings(self.db), DAYS)

    def test_overlapping_daily_and_weekly_reports_are_one_occurrence(self):
        recurrences = by(self.rows([OVERLAP]), pr.RECURRENCES)
        self.assertEqual(recurrences["2026-12-22"]["value"], 0)
        self.assertEqual(recurrences["2026-12-22"]["detail"]["overlapping_reports"], 1)
        self.assertEqual(recurrences["2026-12-23"]["value"], 1)
        self.assertEqual(recurrences["2026-12-23"]["detail"]["undated_evidence"], 1)

    def test_a_reopened_finding_has_two_verified_resolutions_and_one_reopen(self):
        rows = self.rows([REOPENED])
        resolution = by(rows, pr.RESOLUTION_HOURS)
        self.assertEqual(resolution["2026-12-23"]["value"], 36.0)
        self.assertEqual(resolution["2026-12-23"]["detail"]["resolved"], 1)
        self.assertEqual(resolution["2026-12-25"]["value"], 24.0)
        self.assertIsNone(resolution["2026-12-24"]["value"])
        self.assertEqual({d: r["value"] for d, r in by(rows, pr.REOPENS).items() if r["value"]}, {"2026-12-24": 1})
        opened = by(rows, pr.OPEN_FINDINGS)
        self.assertEqual([opened[d]["value"] for d in DAYS[1:]], [1, 0, 1, 0, 0])
        self.assertEqual(by(rows, pr.RECURRENCE_PCT)["2026-12-26"]["value"], 100.0)

    def test_partial_and_missing_data_are_unknown_not_zero(self):
        rows = self.rows([OVERLAP, REOPENED], received=datetime(2026, 12, 24, 9, 0, tzinfo=timezone.utc))
        opened = by(rows, pr.OPEN_FINDINGS)
        self.assertIsNone(opened["2026-12-21"]["value"])
        self.assertIn("before Bullpen tracked", opened["2026-12-21"]["detail"]["evidence"])
        self.assertFalse(opened["2026-12-23"]["detail"]["partial_day"])
        self.assertTrue(opened["2026-12-24"]["detail"]["partial_day"])
        self.assertIsNone(opened["2026-12-25"]["value"])
        self.assertIn("no Bullpen audit-finding intake", opened["2026-12-25"]["detail"]["evidence"])
        self.assertEqual(by(rows, pr.RECURRENCE_PCT)["2026-12-23"]["detail"]["findings_in_window"], 2)

    def test_a_finding_without_history_falls_back_to_its_dates(self):
        bare = finding(FIRST, "resolved", [], [], firstSeen="2026-12-22T00:00:00Z", resolvedAt="2026-12-22T10:00:00Z")
        resolution = by(self.rows([bare]), pr.RESOLUTION_HOURS)["2026-12-22"]
        self.assertEqual((resolution["value"], resolution["detail"]["history_missing"]), (10.0, 1))

    def test_ingesting_twice_and_collecting_twice_change_nothing(self):
        lock = threading.Lock()
        job = collectors.process_review_job(None, 3600)
        first = pr.ingest_findings(self.db, {"findings": [OVERLAP, REOPENED]}, "bullpen", NOW)
        again = pr.ingest_findings(self.db, {"findings": [OVERLAP, REOPENED]}, "bullpen", NOW)
        self.assertEqual((first["new_reports"], again["new_reports"], again["new_evidence"]), (8, 0, 0))
        collectors.run_job(self.db, lock, job, lambda: NOW)
        before = self.db.execute("SELECT metric, day, value, detail FROM metric_values ORDER BY metric, day").fetchall()
        collectors.run_job(self.db, lock, job, lambda: NOW)
        after = self.db.execute("SELECT metric, day, value, detail FROM metric_values ORDER BY metric, day").fetchall()
        self.assertEqual([tuple(r) for r in before], [tuple(r) for r in after])
        self.assertEqual(len(after), len(pr.METRICS) * pr.WINDOW_DAYS)

    def test_titles_are_never_stored(self):
        pr.ingest_findings(self.db, {"findings": [OVERLAP]}, "bullpen", NOW)
        dump = "\n".join(self.db.iterdump())
        self.assertNotIn("secret title", dump)
        self.assertIn(FIRST, dump)

    def test_bad_findings_are_refused(self):
        for body in (None, {"findings": [{"id": "AF-x", "state": "open"}]},
                     {"findings": [finding(FIRST, None, [], [])]},
                     {"findings": [finding(FIRST, "open", [report("DOC 1", "2026-12-22T00:00:00Z", "new")], [])]}):
            with self.subTest(body=body), self.assertRaises(store.InvalidInput):
                pr.ingest_findings(self.db, body, "bullpen", NOW)


def event(task, kind, at, actor="agent", body=None):
    return {"id": f"{task}-{kind}-{at}", "task_id": task, "kind": kind, "created_at": at, "actor": actor,
            "body": None if body is None else json.dumps(body)}


def blocked(task, at, reason, actor="agent"):
    return event(task, "updated", at, actor, {"status": "blocked", "blocker": {"reason": reason}})


SYNCED = datetime(2026, 12, 26, 0, 0, tzinfo=timezone.utc)


class BaselineRulesTest(unittest.TestCase):
    def test_unchanged_blocker_retries(self):
        events = [
            event("t1", "claim", "2026-12-23T01:00:00Z"), blocked("t1", "2026-12-23T02:00:00Z", "Workbench 502 at run 41"),
            event("t1", "claim_resumed", "2026-12-24T01:00:00Z"),
            blocked("t1", "2026-12-24T02:00:00Z", "workbench 502 at run 97"),
            event("t2", "claim", "2026-12-23T01:00:00Z"), blocked("t2", "2026-12-23T02:00:00Z", "needs Kevin"),
            event("t2", "claim", "2026-12-24T03:00:00Z"), blocked("t2", "2026-12-24T04:00:00Z", "tests fail"),
            event("t3", "claim", "2026-12-23T01:00:00Z"), blocked("t3", "2026-12-23T02:00:00Z", "x"),
            event("t3", "claim", "2026-12-24T05:00:00Z"),
            event("t4", "claim", "2026-12-24T05:00:00Z", actor="kevin"),
        ]
        rows = by(pr.retry_rows(events, "kevin", SYNCED, DAYS), pr.UNCHANGED_RETRIES)
        self.assertEqual(rows["2026-12-24"]["value"], 1)
        self.assertEqual({k: rows["2026-12-24"]["detail"][k] for k in ("retries_after_block", "unchanged", "changed",
                                                                      "not_blocked_again")},
                         {"retries_after_block": 3, "unchanged": 1, "changed": 1, "not_blocked_again": 1})
        self.assertEqual(rows["2026-12-23"]["value"], 0)
        self.assertIsNone(rows["2026-12-26"]["value"])
        self.assertTrue(pr.retry_rows(events, "kevin", None, DAYS)[0]["detail"]["evidence"].startswith("unknown"))

    def test_duplicate_infra_requests(self):
        tasks = [
            {"id": 1, "title": "Add runner #3", "labels": ["infra"], "created_at": "2026-12-22T01:00:00Z", "status": "open"},
            {"id": 2, "title": "add runner 4!", "labels": "infra,p2", "created_at": "2026-12-23T01:00:00Z", "status": "open"},
            {"id": 3, "title": "Rotate certs", "labels": ["infra"], "created_at": "2026-12-22T01:00:00Z", "status": "done",
             "completed_at": "2026-12-22T05:00:00Z"},
            {"id": 4, "title": "Rotate certs", "labels": ["infra"], "created_at": "2026-12-23T02:00:00Z", "status": "open"},
            {"id": 5, "title": "Add runner", "labels": ["app"], "created_at": "2026-12-23T03:00:00Z", "status": "open"},
        ]
        rows = by(pr.duplicate_infra_rows(tasks, SYNCED, DAYS), pr.DUPLICATE_INFRA)
        self.assertEqual((rows["2026-12-23"]["value"], rows["2026-12-23"]["detail"]["infra_requests"]), (1, 2))
        self.assertEqual(rows["2026-12-22"]["value"], 0)

    def test_usage_coverage(self):
        events = [event("t1", "claim", "2026-12-23T01:00:00Z"), event("t2", "claim", "2026-12-23T02:00:00Z"),
                  event("t2", "updated", "2026-12-23T03:00:00Z", body={"status": "done"})]
        usage = [{"id": "u1", "task_id": "t1", "created_at": "2026-12-23T05:00:00Z"},
                 {"id": "u2", "task_id": "t2", "created_at": "2026-12-24T05:00:00Z"}]
        rows = by(pr.usage_coverage_rows(events, usage, None, SYNCED, DAYS), pr.USAGE_COVERAGE)
        self.assertEqual(rows["2026-12-23"]["value"], 50.0)
        self.assertIsNone(rows["2026-12-22"]["value"])
        unsynced = by(pr.usage_coverage_rows(events, usage, None, None, DAYS), pr.USAGE_COVERAGE)["2026-12-23"]
        self.assertIsNone(unsynced["value"])

    def test_world_auto_recovery(self):
        restarts = [
            {"service": "world", "started_at": "2026-12-23T01:00:00+00:00", "ready_at": "2026-12-23T01:01:00+00:00",
             "end_event": "first health check 200"},
            {"service": "world-api", "started_at": "2026-12-23T02:00:00+00:00", "ready_at": "2026-12-23T03:00:00+00:00",
             "end_event": "manual restart by Kevin"},
            {"service": "world", "started_at": "2026-12-23T04:00:00+00:00", "ready_at": None, "end_event": None},
            {"service": "runner-1", "started_at": "2026-12-23T04:00:00+00:00", "ready_at": None, "end_event": None},
        ]
        row = by(pr.world_recovery_rows(restarts, DAYS), pr.WORLD_RECOVERY)["2026-12-23"]
        self.assertEqual((row["value"], row["detail"]["pending"], row["detail"]["world_restarts"]), (50.0, 1, 3))

    def test_series_without_a_source_name_the_missing_input(self):
        rows = pr.missing_input_rows(DAYS)
        self.assertEqual({row["metric"] for row in rows}, {pr.UNAUTHORIZED_ACTIONS, pr.RELEASE_DELAYS})
        self.assertTrue(all(row["value"] is None and row["detail"]["needs"] for row in rows))


class FailedFetchTest(unittest.TestCase):
    def setUp(self):
        self.db = open_db()
        pr.ingest_findings(self.db, {"findings": [OVERLAP]}, "bullpen", NOW)
        collectors.register(self.db, [collectors.process_review_job(None, 3600)], NOW)
        with self.db:
            self.db.execute("INSERT INTO service_restarts VALUES ('world', '2026-12-23T01:00:00+00:00', 'restart', "
                            "'2026-12-23T01:01:00+00:00', 'health check 200', 'test')")

    def run_with(self, pull):
        return collectors.run_job(self.db, threading.Lock(), collectors.process_review_job(None, 3600, pull),
                                  lambda: NOW)

    def values(self, metric):
        return {row["day"]: row for row in collectors.list_metric_values(self.db, metric)}

    def baseline(self, metric):
        return next(e for e in pr.baselines(self.db, {}, NOW)["series"] if e["metric"] == metric)

    def test_a_pull_with_a_handled_finding_and_an_unknown_state_stores_the_rest_and_counts_one(self):
        handled = finding(SECOND, "handled", [report("DOC-2", "2026-12-23T00:00:00Z", "handled")], [])
        invented = finding("AF-00000000ff", "invented", [report("DOC-3", "2026-12-23T00:00:00Z", "new")], [])
        result = self.run_with(lambda: {"findings": [handled, invented, OVERLAP]})
        self.assertEqual(result["status"], "ok")
        stored = dict(self.db.execute("SELECT id, state FROM audit_findings").fetchall())
        self.assertEqual(stored, {OVERLAP["id"]: OVERLAP["state"], SECOND: "handled"})
        self.assertEqual(self.db.execute("SELECT state FROM audit_finding_reports WHERE finding_id = ?",
                                         (SECOND,)).fetchone()[0], "handled")
        for metric in pr.FINDING_METRICS:
            self.assertEqual(self.values(metric)["2026-12-24"]["detail"][pr.SKIPPED], 1)
            self.assertEqual(self.baseline(metric)[pr.SKIPPED], 1)
        self.assertEqual(pr.baselines(self.db, {}, NOW)["findings_by_state"]["handled"], 1)

        self.assertEqual(self.run_with(lambda: {"findings": [handled]})["status"], "ok")
        self.assertNotIn(pr.SKIPPED, self.baseline(pr.OPEN_FINDINGS))

    def test_an_unknown_history_state_skips_only_that_entry(self):
        history = [report("DOC-2", "2026-12-23T00:00:00Z", "new"), report("DOC-3", "2026-12-24T00:00:00Z", "invented")]
        result = pr.ingest_findings(self.db, {"findings": [finding(SECOND, "open", history, [])]}, "bullpen", NOW)
        self.assertEqual((result["findings"], result["new_reports"], result["skipped"]), (1, 1, 1))

    def assert_stored_and_marked(self, result, error_type):
        self.assertEqual(result["status"], "failed")
        self.assertIn(error_type, result["error"])
        job = collectors.collector_status(self.db, NOW)["jobs"][0]
        self.assertEqual((job["last_status"], job["last_success_at"]), ("failed", None))
        self.assertIn(error_type, job["last_error"])
        stored = self.db.execute("SELECT COUNT(*) FROM metric_values").fetchone()[0]
        self.assertEqual(stored, len(pr.METRICS) * pr.WINDOW_DAYS)
        self.assertEqual(self.db.execute("SELECT rows FROM collector_runs").fetchone()[0], stored)
        self.assertEqual(self.values(pr.WORLD_RECOVERY)["2026-12-23"]["value"], 100.0)
        for metric in pr.METRICS:
            marked = metric in pr.FINDING_METRICS
            self.assertEqual(pr.NOT_REFRESHED in self.values(metric)["2026-12-23"]["detail"], marked, metric)
            self.assertEqual(pr.NOT_REFRESHED in self.baseline(metric), marked, metric)
        self.assertIn(error_type, self.baseline(pr.OPEN_FINDINGS)[pr.NOT_REFRESHED])

    def test_a_failed_fetch_stores_the_other_rows_and_shows_the_failure(self):
        def unreachable():
            raise urllib.error.URLError("Connection refused")

        self.assert_stored_and_marked(self.run_with(unreachable), "URLError")

    def test_an_unreadable_view_is_a_failed_fetch(self):
        self.assert_stored_and_marked(self.run_with(lambda: {"error": "nope"}), "InvalidInput")

    def test_a_successful_fetch_clears_the_marking(self):
        self.run_with(lambda: (_ for _ in ()).throw(TimeoutError()))
        self.assertEqual(self.run_with(lambda: {"findings": [OVERLAP, REOPENED]})["status"], "ok")
        self.assertNotIn(pr.NOT_REFRESHED, self.values(pr.OPEN_FINDINGS)["2026-12-23"]["detail"])
        self.assertNotIn(pr.NOT_REFRESHED, self.baseline(pr.OPEN_FINDINGS))
        self.assertEqual(self.baseline(pr.OPEN_FINDINGS)["latest"], 1)
        self.assertEqual(collectors.collector_status(self.db, NOW)["jobs"][0]["last_error"], None)


class ProcessRoutesTest(ServerCase):
    def test_findings_are_posted_and_baselines_come_before_targets(self):
        status, body = self.post("/process/audit-findings", {"findings": [OVERLAP, REOPENED]})
        self.assertEqual((status, body["findings"]), (200, 2))
        self.assertEqual(self.post("/process/audit-findings", {"findings": [{"id": "x"}]})[0], 400)
        reader = tokens.mint(self.server.connection, "reader", [tokens.APPROVE])["token"]
        self.assertEqual(self.request("/process/audit-findings", b'{"findings": []}', token=reader)[0], 403)
        job = next(job for job in self.server.collector_scheduler.jobs if job.name == pr.JOB)
        collectors.run_job(self.server.connection, threading.Lock(), job)
        status, body = self.get("/process/baselines")
        self.assertEqual(status, 200)
        self.assertEqual(body["findings_by_state"], {"new": 0, "open": 1, "waiting": 0, "handled": 0, "resolved": 1, "reopened": 0})
        series = {entry["metric"]: entry for entry in body["series"]}
        self.assertEqual(set(series), set(pr.METRICS))
        self.assertTrue(series[pr.OPEN_FINDINGS]["target"].startswith("no target yet"))
        self.assertIn("missing_input", series[pr.RELEASE_DELAYS])
        self.assertNotIn("secret title", json.dumps(body))


if __name__ == "__main__":
    unittest.main()
