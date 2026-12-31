"""Collector jobs: daily series, heartbeats, missed-run alerts, restart intake and routes."""

import json
import tempfile
import threading
import time
import unittest
import urllib.error
import urllib.request
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest import mock

from boardroom import collectors, okr_rules, store, sync, tokens
from boardroom.collectors import Job
from test_server import ServerCase

NOW = datetime(2026, 12, 19, 18, 0, tzinfo=timezone.utc)
LABEL = "runner-x"


def open_db():
    connection = store.open_store(":memory:")
    sync.ensure_sync_schema(connection)
    collectors.ensure_collector_schema(connection)
    return connection


class Clock:
    def __init__(self, now=NOW):
        self.now = now

    def __call__(self):
        return self.now


def fixed_job(name="demo", interval=3600.0, rows=None, error=None):
    def collect(now, read):
        if error is not None:
            raise error
        return rows if rows is not None else [
            {"day": "2026-12-18", "metric": "demo_metric", "value": 4.0, "detail": {"n": 1}},
            {"day": "2026-12-19", "metric": "demo_metric", "value": None, "detail": {"n": 0}},
        ]
    return Job(name, interval, collect)


class RunJobTest(unittest.TestCase):
    def setUp(self):
        self.db = open_db()
        self.lock = threading.Lock()
        self.clock = Clock()

    def heartbeat(self, name="demo"):
        return dict(self.db.execute("SELECT * FROM collector_jobs WHERE job = ?", (name,)).fetchone())

    def test_a_run_writes_the_daily_series_and_a_heartbeat(self):
        job = fixed_job()
        collectors.register(self.db, [job], NOW)
        result = collectors.run_job(self.db, self.lock, job, self.clock)
        self.assertEqual(result, {"job": "demo", "status": "ok", "rows": 2})
        values = collectors.list_metric_values(self.db, "demo_metric")
        self.assertEqual([(v["day"], v["value"], v["detail"]) for v in values],
                         [("2026-12-18", 4.0, {"n": 1}), ("2026-12-19", None, {"n": 0})])
        beat = self.heartbeat()
        self.assertEqual((beat["last_status"], beat["last_success_at"], beat["last_rows"]),
                         ("ok", "2026-12-19T18:00:00+00:00", 2))
        runs = self.db.execute("SELECT job, status, rows FROM collector_runs").fetchall()
        self.assertEqual([tuple(run) for run in runs], [("demo", "ok", 2)])

    def test_a_rerun_replaces_the_value_for_the_same_day(self):
        collectors.register(self.db, [fixed_job()], NOW)
        collectors.run_job(self.db, self.lock, fixed_job(), self.clock)
        rows = [{"day": "2026-12-18", "metric": "demo_metric", "value": 5.0, "detail": {}}]
        collectors.run_job(self.db, self.lock, fixed_job(rows=rows), self.clock)
        self.assertEqual([v["value"] for v in collectors.list_metric_values(self.db, "demo_metric")], [5.0, None])

    def test_okrs_linked_to_a_metric_get_its_daily_values(self):
        okr = store.create_okr(self.db, {"objective": "Fast runners", "key_result": "pickup", "target": 30,
                                         "target_date": "2027-03-31", "metric": "demo_metric"})
        other = store.create_okr(self.db, {"objective": "Other", "key_result": "x", "target": 1,
                                           "target_date": "2027-03-31"})
        collectors.register(self.db, [fixed_job()], NOW)
        collectors.run_job(self.db, self.lock, fixed_job(), self.clock)
        self.assertEqual(store.list_okr_values(self.db, okr["id"]), [{"day": "2026-12-18", "value": 4.0}])
        self.assertEqual(store.list_okr_values(self.db, other["id"]), [])
        recorded_by = self.db.execute("SELECT recorded_by FROM okr_values").fetchone()[0]
        self.assertEqual(recorded_by, "collector:demo")

    def test_okr_metric_names_are_validated(self):
        with self.assertRaises(store.InvalidInput):
            store.create_okr(self.db, {"objective": "o", "key_result": "k", "target": 1, "target_date": "2027-01-01",
                                       "metric": "Bad Name"})

    def test_a_failed_run_keeps_the_last_success_and_records_the_error(self):
        collectors.register(self.db, [fixed_job()], NOW)
        collectors.run_job(self.db, self.lock, fixed_job(), self.clock)
        self.clock.now = NOW + timedelta(hours=1)
        result = collectors.run_job(self.db, self.lock, fixed_job(error=RuntimeError("GitHub returned HTTP 502")),
                                    self.clock)
        self.assertEqual(result["status"], "failed")
        beat = self.heartbeat()
        self.assertEqual((beat["last_status"], beat["last_success_at"]), ("failed", "2026-12-19T18:00:00+00:00"))
        self.assertIn("HTTP 502", beat["last_error"])

    def test_a_missed_run_raises_one_alert_until_the_job_succeeds_again(self):
        job = fixed_job()
        collectors.register(self.db, [job], NOW)
        collectors.run_job(self.db, self.lock, job, self.clock)
        within = NOW + timedelta(hours=2)
        self.assertEqual(collectors.check_missed(self.db, within), [])
        late = NOW + timedelta(hours=2, minutes=6)
        raised = collectors.check_missed(self.db, late)
        self.assertEqual([(a["job"], a["kind"]) for a in raised], [("demo", "missed_run")])
        self.assertIn("no successful run since 2026-12-19T18:00:00+00:00", raised[0]["message"])
        self.assertEqual(collectors.check_missed(self.db, late + timedelta(hours=5)), [])
        self.assertTrue(collectors.collector_status(self.db, late)["jobs"][0]["overdue"])
        self.clock.now = late
        collectors.run_job(self.db, self.lock, job, self.clock)
        self.assertEqual(collectors.list_alerts(self.db, open_only=True), [])
        self.assertEqual(collectors.list_alerts(self.db)[0]["resolved_at"], "2026-12-19T20:06:00+00:00")
        self.assertFalse(collectors.collector_status(self.db, late)["jobs"][0]["overdue"])

    def test_a_job_that_never_succeeded_alerts_after_its_grace_from_registration(self):
        collectors.register(self.db, [fixed_job()], NOW)
        raised = collectors.check_missed(self.db, NOW + timedelta(hours=3))
        self.assertIn("since never", raised[0]["message"])

    def test_a_job_is_due_once_its_interval_has_passed_since_the_last_start(self):
        job = fixed_job()
        collectors.register(self.db, [job], NOW)
        self.assertTrue(collectors.due(self.db, job, NOW))
        collectors.run_job(self.db, self.lock, job, self.clock)
        self.assertFalse(collectors.due(self.db, job, NOW + timedelta(minutes=59)))
        self.assertTrue(collectors.due(self.db, job, NOW + timedelta(hours=1)))


class SchedulerTest(unittest.TestCase):
    def test_the_scheduler_runs_due_jobs_and_notifies_missed_runs(self):
        db = open_db()
        lock = threading.Lock()
        clock = Clock()
        alerts = []
        ran = threading.Event()
        good = fixed_job("good", interval=10800.0)
        original = good.collect
        good.collect = lambda now, read: (ran.set(), original(now, read))[1]
        broken = fixed_job("broken", error=RuntimeError("down"))
        scheduler = collectors.CollectorScheduler(db, lock, [good, broken], alerts.append, tick=0.01, clock=clock)
        scheduler.start()
        try:
            self.assertTrue(ran.wait(5))
            deadline = time.monotonic() + 5
            while time.monotonic() < deadline:
                with lock:
                    statuses = {row[0]: row[1] for row in db.execute("SELECT job, last_status FROM collector_jobs")}
                if statuses == {"good": "ok", "broken": "failed"}:
                    break
                time.sleep(0.01)
            self.assertEqual(statuses, {"good": "ok", "broken": "failed"})
            clock.now = NOW + timedelta(hours=1, minutes=30)
            self.assertEqual(scheduler.check(), [])
            clock.now = NOW + timedelta(hours=3)
            deadline = time.monotonic() + 5
            while time.monotonic() < deadline and not any(a["job"] == "broken" for a in alerts):
                time.sleep(0.01)
        finally:
            scheduler.stop(timeout=5)
        self.assertEqual([a["job"] for a in alerts if a["kind"] == "missed_run"], ["broken"])


class SwitchedOffJobTest(unittest.TestCase):
    def test_a_job_no_longer_configured_raises_no_missed_run_alert(self):
        db, lock, clock, sent = open_db(), threading.Lock(), Clock(), []
        kept, removed = fixed_job("kept"), fixed_job("removed")
        collectors.CollectorScheduler(db, lock, [kept, removed], sent.append, clock=clock)
        collectors.run_job(db, lock, kept, clock)
        collectors.check_missed(db, NOW + timedelta(hours=3))
        clock.now = NOW + timedelta(hours=3)
        restarted = collectors.CollectorScheduler(db, lock, [kept], sent.append, clock=clock)
        collectors.run_job(db, lock, kept, clock)
        clock.now += timedelta(hours=3)
        collectors.run_job(db, lock, kept, clock)
        self.assertEqual(restarted.check(), [])
        self.assertEqual(collectors.list_alerts(db, open_only=True), [])
        self.assertEqual([job["job"] for job in collectors.collector_status(db, clock.now)["jobs"]], ["kept", "removed"])
        self.assertEqual(sorted(alert["job"] for alert in collectors.list_alerts(db)), ["kept", "removed"])


class AlertDeliveryTest(unittest.TestCase):
    """BOARDROOM-33: an alert stays unsent, and is posted again, until the webhook takes it."""

    def setUp(self):
        self.db = open_db()
        self.clock = Clock()
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.url_file = Path(folder.name) / "webhook"
        self.url_file.write_text("http://alerts.invalid/hook\n", encoding="utf-8")
        self.posted = []
        self.failures = 0
        opened = mock.patch.object(urllib.request, "urlopen", self.urlopen)
        opened.start()
        self.addCleanup(opened.stop)

    def urlopen(self, request, timeout):
        if self.failures:
            self.failures -= 1
            raise urllib.error.URLError("unreachable")
        self.posted.append(json.loads(request.data))
        return mock.Mock()

    def scheduler(self):
        notify = collectors.webhook_notifier({collectors.ALERT_WEBHOOK_FILE_ENV: str(self.url_file)})
        return collectors.CollectorScheduler(self.db, threading.Lock(), [fixed_job()], notify, clock=self.clock)

    def notified_at(self):
        return [alert["notified_at"] for alert in collectors.list_alerts(self.db)]

    def test_a_failed_post_is_sent_on_the_next_check_and_then_no_more(self):
        scheduler = self.scheduler()
        self.clock.now = NOW + timedelta(hours=3)
        self.failures = 1
        with self.assertLogs("boardroom.collectors", "ERROR") as logs:
            scheduler.check()
        self.assertIn("URLError", logs.output[0])
        self.assertNotIn("alerts.invalid", logs.output[0])
        self.assertEqual((self.posted, self.notified_at()), ([], [None]))
        self.clock.now += timedelta(minutes=1)
        self.assertEqual(scheduler.check(), [])
        self.assertEqual([(p["job"], p["kind"]) for p in self.posted], [("demo", "missed_run")])
        self.assertEqual(self.notified_at(), ["2026-12-19T21:01:00+00:00"])
        scheduler.check()
        self.assertEqual(len(self.posted), 1)

    def test_a_successful_first_post_is_not_sent_again_even_after_a_restart(self):
        scheduler = self.scheduler()
        self.clock.now = NOW + timedelta(hours=3)
        scheduler.check()
        scheduler.check()
        self.scheduler().check()
        self.assertEqual(len(self.posted), 1)
        self.assertEqual(self.notified_at(), ["2026-12-19T21:00:00+00:00"])

    def test_an_unsent_alert_is_posted_after_a_restart_and_a_resolved_one_is_not(self):
        scheduler = self.scheduler()
        self.clock.now = NOW + timedelta(hours=3)
        self.failures = 1
        with self.assertLogs("boardroom.collectors", "ERROR"):
            scheduler.check()
        self.scheduler().check()
        self.assertEqual(len(self.posted), 1)
        self.db.execute("UPDATE alerts SET notified_at = NULL, resolved_at = 'x'")
        self.db.execute("UPDATE collector_jobs SET last_success_at = ?", (collectors.iso(self.clock.now),))
        self.scheduler().check()
        self.assertEqual(len(self.posted), 1)

    def test_an_alerts_table_from_before_gains_the_column(self):
        self.db.execute("ALTER TABLE alerts DROP COLUMN notified_at")
        self.db.execute("INSERT INTO alerts (job, kind, message, raised_at) VALUES ('demo', 'missed_run', 'm', 'r')")
        collectors.ensure_collector_schema(self.db)
        collectors.ensure_collector_schema(self.db)
        self.assertEqual(self.notified_at(), [None])


class FakeGitHub:
    def __init__(self, jobs, runs):
        self._jobs, self._runs = jobs, runs
        self.annotation_calls = []

    def runs(self, repo, since_day):
        self.since = since_day
        return self._runs

    def jobs(self, repo, run_id):
        return self._jobs

    def pulls(self, repo, head):
        return []

    def annotations(self, repo, job_id):
        self.annotation_calls.append(job_id)
        return []


class SourceJobsTest(unittest.TestCase):
    def setUp(self):
        self.db = open_db()
        self.lock = threading.Lock()

    def test_the_github_job_writes_a_daily_value_for_every_runner_okr(self):
        day = "2026-12-18"
        jobs = [
            {"id": 1, "labels": [LABEL], "conclusion": "success", "steps": [], "status": "completed", "runner_name": "r",
             "created_at": f"{day}T10:00:00Z", "started_at": f"{day}T10:01:00Z", "completed_at": f"{day}T10:11:00Z"},
            {"id": 2, "labels": [LABEL], "conclusion": "failure", "status": "completed", "runner_name": "r",
             "steps": [{"name": "Set up job", "conclusion": "failure"}],
             "created_at": f"{day}T10:00:00Z", "started_at": f"{day}T10:02:00Z", "completed_at": f"{day}T10:03:00Z"},
        ]
        runs = [{"id": 7, "event": "pull_request", "head_sha": "a", "pull_requests": [{"number": 3}],
                 "status": "completed", "conclusion": "success",
                 "created_at": f"{day}T10:00:00Z", "updated_at": f"{day}T10:12:00Z"}]
        client = FakeGitHub(jobs, runs)
        job = collectors.github_job(client, ["o/r"], LABEL, 16, 3600)
        collectors.register(self.db, [job], NOW)
        self.assertEqual(collectors.run_job(self.db, self.lock, job, Clock())["status"], "ok")
        self.assertEqual(client.since, "2026-12-12")
        self.assertEqual(client.annotation_calls, [2])
        series = {metric: {v["day"]: v["value"] for v in collectors.list_metric_values(self.db, metric)}
                  for metric in collectors.JOB_METRICS[collectors.GITHUB_ACTIONS]}
        for metric, values in series.items():
            self.assertEqual(len(values), 7, metric)
        self.assertEqual(series[okr_rules.PICKUP_P50][day], 90.0)
        self.assertEqual(series[okr_rules.RUNNER_SUCCESS][day], 50.0)
        self.assertEqual(series[okr_rules.MINUTES_SHARE][day], 100.0)
        self.assertEqual(series[okr_rules.CI_PER_PR_MEDIAN][day], 12.0)
        self.assertIsNone(series[okr_rules.PEAK_QUEUE_P90][day])

    def put(self, resource, item):
        self.db.execute("INSERT INTO workbench_records (resource, id, updated_at, body, synced_at) VALUES (?, ?, ?, ?, ?)",
                        (resource, str(item["id"]), "2026-12-19T00:00:00Z", json.dumps(item), "2026-12-19T00:00:00Z"))

    def test_the_workbench_feed_job_reads_synced_records(self):
        done = datetime(2026, 12, 18, 10, tzinfo=timezone.utc).timestamp()
        self.put("tasks", {"id": 1, "status": "done", "completed_at": done})
        self.put("task_events", {"id": 10, "task_id": 1, "kind": "claim", "actor": "agent", "created_at": done - 60})
        self.put("auth_daily", {"id": "2026-12-18", "day": "2026-12-18", "authenticated": 9, "unauthenticated": 1})
        job = collectors.workbench_feed_job("human", 3600)
        collectors.register(self.db, [job], NOW)
        collectors.run_job(self.db, self.lock, job, Clock())
        completion = {v["day"]: v["value"] for v in collectors.list_metric_values(self.db, okr_rules.AGENT_COMPLETION)}
        coverage = {v["day"]: v["value"] for v in collectors.list_metric_values(self.db, okr_rules.AUTH_COVERAGE)}
        self.assertEqual((len(completion), completion["2026-12-18"]), (30, 100.0))
        self.assertEqual(coverage["2026-12-18"], 90.0)

    def test_without_a_human_actor_the_feed_job_skips_completion(self):
        job = collectors.workbench_feed_job(None, 3600)
        collectors.register(self.db, [job], NOW)
        collectors.run_job(self.db, self.lock, job, Clock())
        self.assertNotIn(okr_rules.AGENT_COMPLETION, collectors.list_metrics(self.db))
        self.assertIn(okr_rules.POLICY_BLOCKS, collectors.list_metrics(self.db))

    def test_the_feed_job_counts_test_policy_blocks_only_on_days_a_sync_covers(self):
        block = datetime(2026, 12, 19, 10, tzinfo=timezone.utc).timestamp()
        self.put("task_events", {"id": 20, "task_id": 2, "kind": "claim", "actor": "agent", "created_at": block - 60})
        self.put("task_events", {"id": 21, "task_id": 2, "kind": "agent_block_classified", "actor": "agent",
                                 "body": "test_policy", "created_at": block})
        job = collectors.workbench_feed_job("human", 3600)
        collectors.register(self.db, [job], NOW)
        collectors.run_job(self.db, self.lock, job, Clock())
        before = {v["day"]: v["value"] for v in collectors.list_metric_values(self.db, okr_rules.POLICY_BLOCKS)}
        self.assertIsNone(before["2026-12-19"])
        self.db.execute("INSERT INTO sync_runs (started_at, finished_at, status) VALUES (?, ?, 'ok')",
                        ("2026-12-19T12:00:00Z", "2026-12-19T12:00:05Z"))
        collectors.run_job(self.db, self.lock, job, Clock())
        after = {v["day"]: v for v in collectors.list_metric_values(self.db, okr_rules.POLICY_BLOCKS)}
        self.assertEqual((after["2026-12-19"]["value"], after["2026-12-18"]["value"]), (1.0, None))
        self.assertTrue(after["2026-12-19"]["detail"]["partial_day"])

    def test_the_restart_job_reads_the_controller_log(self):
        lines = [
            json.dumps({"ts": "2026-12-18T10:00:00Z", "service": "controller", "event": "restart"}),
            "not json",
            json.dumps({"ts": "2026-12-18T10:00:30Z", "service": "runner-1", "event": "restart", "detail": "host boot"}),
            json.dumps({"ts": "2026-12-18T10:01:00Z", "service": "controller", "event": "ready"}),
            json.dumps({"ts": "2026-12-18T10:02:30Z", "service": "runner-1", "event": "ready", "detail": "first job"}),
            json.dumps({"ts": "2026-12-18T11:00:00Z", "service": "runner-2", "event": "restart"}),
        ]
        with tempfile.TemporaryDirectory() as directory:
            log = Path(directory) / "controller.log"
            log.write_text("\n".join(lines) + "\n")
            job = collectors.restarts_job(str(log), 3600)
            collectors.register(self.db, [job], NOW)
            collectors.run_job(self.db, self.lock, job, Clock())
            collectors.run_job(self.db, self.lock, job, Clock())
        values = {v["day"]: v for v in collectors.list_metric_values(self.db, okr_rules.RECOVERY_MEAN)}
        self.assertEqual(len(values), 30)
        self.assertEqual(values["2026-12-18"]["value"], 90.0)
        self.assertEqual(values["2026-12-18"]["detail"]["not_recovered"], 1)
        stored = self.db.execute("SELECT service, start_event, end_event FROM service_restarts ORDER BY service").fetchall()
        self.assertEqual([tuple(row) for row in stored], [("controller", "restart", "ready"),
                                                          ("runner-1", "host boot", "first job"),
                                                          ("runner-2", "restart", None)])


class RestatedUnknownTest(unittest.TestCase):
    def setUp(self):
        self.db, self.lock = open_db(), threading.Lock()

    def okr(self, metric):
        return store.create_okr(self.db, {"objective": "o", "key_result": "k", "target": 1,
                                          "target_date": "2027-03-31", "metric": metric})["id"]

    def run_at(self, job, moment):
        collectors.register(self.db, [job], moment)
        self.assertEqual(collectors.run_job(self.db, self.lock, job, Clock(moment))["status"], "ok")

    def values(self, okr):
        return [(v["day"], v["value"]) for v in store.list_okr_values(self.db, okr)]

    def put(self, resource, item):
        self.db.execute("INSERT OR REPLACE INTO workbench_records (resource, id, updated_at, body, synced_at) "
                        "VALUES (?, ?, ?, ?, ?)", (resource, str(item["id"]), "2026-12-19T00:00:00Z",
                                                   json.dumps(item), "2026-12-19T00:00:00Z"))

    def completed_task(self):
        done = datetime(2026, 12, 18, 10, tzinfo=timezone.utc).timestamp()
        self.put("tasks", {"id": 1, "status": "done", "completed_at": done})
        self.put("task_events", {"id": 10, "task_id": 1, "kind": "claim", "actor": "agent", "created_at": done - 60})
        okr = self.okr(okr_rules.AGENT_COMPLETION)
        self.run_at(collectors.workbench_feed_job("human", 3600), NOW)
        self.assertEqual(self.values(okr), [("2026-12-18", 100.0)])
        return okr

    def test_a_reopened_task_takes_its_completion_value_off_the_okr(self):
        okr = self.completed_task()
        self.put("tasks", {"id": 1, "status": "ready"})
        self.run_at(collectors.workbench_feed_job("human", 3600), NOW)
        self.assertEqual(self.values(okr), [])

    def test_a_value_posted_by_a_person_survives_the_restatement(self):
        okr = self.completed_task()
        store.record_okr_value(self.db, okr, {"day": "2026-12-18", "value": 70}, "owner")
        self.put("tasks", {"id": 1, "status": "ready"})
        self.run_at(collectors.workbench_feed_job("human", 3600), NOW)
        self.assertEqual(self.values(okr), [("2026-12-18", 70.0)])

    def test_the_value_stays_when_its_inputs_can_no_longer_be_seen(self):
        for gone in ("tasks", "task_events"):
            with self.subTest(gone=gone):
                self.setUp()
                okr = self.completed_task()
                self.db.execute("DELETE FROM workbench_records WHERE resource = ?", (gone,))
                self.run_at(collectors.workbench_feed_job("human", 3600), NOW)
                self.assertEqual(self.values(okr), [("2026-12-18", 100.0)])

    def test_a_runner_job_whose_run_left_the_window_keeps_its_pickup_value(self):
        job = {"id": 1, "labels": [LABEL], "conclusion": "success", "status": "completed", "runner_name": "r",
               "steps": [], "created_at": "2026-12-09T23:58:00Z", "started_at": "2026-12-10T00:01:00Z",
               "completed_at": "2026-12-10T00:05:00Z"}
        okr = self.okr(okr_rules.PICKUP_P50)
        for day in (10, 15, 16, 17):
            runs = [{"id": 7, "created_at": "2026-12-08T12:00:00Z"}] if day <= 15 else []
            client = FakeGitHub([job] if runs else [], runs)
            self.run_at(collectors.github_job(client, ["o/r"], LABEL, 16, 3600),
                        datetime(2026, 12, day, 12, tzinfo=timezone.utc))
            self.assertEqual(self.values(okr), [("2026-12-10", 180.0)], day)

    def ci_run(self, run_id, **changes):
        return {"id": run_id, "event": "pull_request", "head_sha": "a", "pull_requests": [{"number": 3}],
                "status": "completed", "conclusion": "success", "created_at": "2026-12-18T10:00:00Z",
                "updated_at": "2026-12-18T10:12:00Z", **changes}

    def test_ci_time_leaves_the_okr_when_a_later_run_fails_the_commit_the_same_day(self):
        okr = self.okr(okr_rules.CI_PER_PR_MEDIAN)

        def collect(runs):
            self.run_at(collectors.github_job(FakeGitHub([], runs), ["o/r"], LABEL, 16, 3600), NOW)
            return self.values(okr)

        self.assertEqual(collect([self.ci_run(1)]), [("2026-12-18", 12.0)])
        self.assertEqual(collect([]), [("2026-12-18", 12.0)])
        failed = self.ci_run(2, conclusion="failure", created_at="2026-12-18T11:00:00Z",
                             updated_at="2026-12-18T11:05:00Z")
        self.assertEqual(collect([failed]), [])

    def test_auth_coverage_leaves_the_okr_when_the_day_is_restated_as_no_requests(self):
        okr = self.okr(okr_rules.AUTH_COVERAGE)
        job = collectors.workbench_feed_job(None, 3600)
        counter = {"id": "2026-12-18", "day": "2026-12-18", "authenticated": 9, "unauthenticated": 1}
        self.put("auth_daily", counter)
        self.run_at(job, NOW)
        self.db.execute("DELETE FROM workbench_records")
        self.run_at(job, NOW)
        self.assertEqual(self.values(okr), [("2026-12-18", 90.0)])
        self.put("auth_daily", {**counter, "authenticated": 0, "unauthenticated": 0})
        self.run_at(job, NOW)
        self.assertEqual(self.values(okr), [])

    def test_policy_counts_leave_the_okr_when_a_day_has_only_unclassified_blocks(self):
        daily, weekly = self.okr(okr_rules.POLICY_BLOCKS), self.okr(okr_rules.POLICY_BLOCKS_7D)
        job = collectors.workbench_feed_job("human", 3600)
        now = datetime(2026, 12, 26, 18, tzinfo=timezone.utc)
        self.db.execute("INSERT INTO sync_runs (started_at, finished_at, status) VALUES (?, ?, 'ok')",
                        ("2026-12-26T12:00:00Z", "2026-12-26T12:00:05Z"))
        self.run_at(job, now)
        self.assertIn(("2026-12-25", 0.0), self.values(daily))
        self.assertIn(("2026-12-26", 0.0), self.values(weekly))
        self.put("task_events", {"id": 30, "task_id": 3, "kind": "updated", "actor": "agent",
                                 "body": json.dumps({"status": "blocked"}),
                                 "created_at": datetime(2026, 12, 25, 9, tzinfo=timezone.utc).timestamp()})
        self.run_at(job, now)
        self.assertNotIn("2026-12-25", dict(self.values(daily)))
        self.assertNotIn("2026-12-26", dict(self.values(weekly)))
        self.assertIn("2026-12-26", dict(self.values(daily)))


class EnvironmentTest(unittest.TestCase):
    def test_only_the_restart_and_process_review_jobs_run_without_github_or_workbench(self):
        self.assertEqual([job.name for job in collectors.jobs_from_environment({}, False)],
                         ["restarts", "process_review"])

    def test_github_needs_repos_and_a_runner_label(self):
        with tempfile.TemporaryDirectory() as directory:
            token = Path(directory) / "token"
            token.write_text("x" * 10)
            with self.assertRaises(ValueError):
                collectors.jobs_from_environment({"GITHUB_TOKEN_FILE": str(token)}, False)
            environ = {"GITHUB_TOKEN_FILE": str(token), "BOARDROOM_GITHUB_REPOS": "o/a, o/b",
                       "BOARDROOM_RUNNER_LABEL": LABEL}
            names = [job.name for job in collectors.jobs_from_environment(environ, True)]
        self.assertEqual(names, ["restarts", "github_actions", "workbench_feed", "process_review"])

    def test_the_interval_must_be_positive(self):
        with self.assertRaises(ValueError):
            collectors.jobs_from_environment({"BOARDROOM_COLLECT_INTERVAL": "0"}, False)


class CollectorRoutesTest(ServerCase):
    def test_restarts_can_be_posted_and_completed_later(self):
        status, body = self.post("/restarts", {"service": "controller", "started_at": "2026-12-18T10:00:00Z",
                                               "start_event": "process start"})
        self.assertEqual((status, body["ready_at"], body["recorded_by"]), (200, None, "chief-of-staff"))
        status, body = self.post("/restarts", {"service": "controller", "started_at": 1797588000,
                                               "start_event": "process start", "ready_at": "2026-12-18T10:00:45Z",
                                               "end_event": "first health check 200"})
        self.assertEqual((status, body["ready_at"]), (200, "2026-12-18T10:00:45+00:00"))
        self.assertEqual(self.post("/restarts", {"service": "bad name", "started_at": 1, "start_event": "x"})[0], 400)

    def test_restart_times_outside_the_calendar_are_refused(self):
        milliseconds = 1798004488880
        before_year_one, after_year_9999 = "0001-01-01T00:00:00+23:59", "9999-12-31T23:59:59-23:59"
        for started_at in (milliseconds, 10**400, -(10**18), before_year_one, after_year_9999):
            with self.subTest(started_at=started_at):
                body = {"service": "runner-1", "start_event": "restart", "started_at": started_at}
                self.assertEqual(self.post("/restarts", body)[0], 400)

    def test_restarts_need_write_access(self):
        reader = tokens.mint(self.server.connection, "approver", [tokens.APPROVE])["token"]
        body = json.dumps({"service": "c", "started_at": 1, "start_event": "x"}).encode()
        self.assertEqual(self.request("/restarts", body, token=reader)[0], 403)

    def test_status_metrics_and_alerts_are_listed_behind_a_token(self):
        self.assertEqual(self.request("/collectors/status", token=None)[0], 401)
        status, body = self.get("/collectors/status")
        self.assertEqual(status, 200)
        self.assertEqual([job["job"] for job in body["jobs"]], ["process_review", "restarts"])
        self.assertEqual(body["jobs"][1]["metrics"], [okr_rules.RECOVERY_MEAN])
        collectors.run_job(self.server.connection, threading.Lock(), self.server.collector_scheduler.jobs[0])
        self.assertEqual(self.get("/metrics"), (200, {"metrics": [okr_rules.RECOVERY_MEAN]}))
        status, body = self.get(f"/metrics/{okr_rules.RECOVERY_MEAN}")
        self.assertEqual((status, len(body["values"])), (200, 30))
        self.assertEqual(self.get("/alerts?open=1"), (200, {"alerts": []}))

    def test_okrs_can_be_linked_to_a_series(self):
        status, okr = self.post("/okrs", {"objective": "o", "key_result": "k", "target": 1, "target_date": "2027-01-01",
                                          "metric": okr_rules.RUNNER_SUCCESS})
        self.assertEqual((status, okr["metric"]), (201, okr_rules.RUNNER_SUCCESS))


if __name__ == "__main__":
    unittest.main()
