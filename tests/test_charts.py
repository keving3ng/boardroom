import json
import shutil
import subprocess
import threading
import unittest
import urllib.request
from datetime import datetime, timedelta, timezone
from pathlib import Path

from boardroom import charts, collectors, okr_rules, store
from test_server import ServerCase

NOW = datetime(2026, 12, 18, 12, 0, tzinfo=timezone.utc)


def open_db():
    connection = store.open_store(":memory:")
    collectors.ensure_collector_schema(connection)
    return connection


def metric_row(day, value, metric=okr_rules.RUNNER_SUCCESS):
    return {"metric": metric, "day": day, "value": value, "detail": {"jobs": 10, "rule": "runner-caused only"}}


def chart(body, key):
    return next(entry for entry in body["charts"] if entry["key"] == key)


class OkrChartsTest(unittest.TestCase):
    def setUp(self):
        self.db = open_db()

    def test_every_instrumented_series_has_a_chart_even_before_its_first_value(self):
        keys = [entry["key"] for entry in charts.okr_charts(self.db)["charts"]]
        self.assertEqual(keys, [f"metric-{metric}" for metric in charts.SERIES])
        for metric in collectors.JOB_METRICS.values():
            for name in metric:
                self.assertIn(name, charts.SERIES)

    def test_an_okr_linked_to_a_series_shows_history_from_before_it_was_created(self):
        collectors.write_rows(self.db, "github_actions", [metric_row("2026-12-01", 91.0)], NOW)
        okr = store.create_okr(self.db, {"objective": "Reliable CI", "key_result": "Runner success", "unit": "%",
                                         "baseline": 90, "target": 99, "target_date": "2027-03-31",
                                         "metric": okr_rules.RUNNER_SUCCESS})
        collectors.write_rows(self.db, "github_actions", [metric_row("2026-12-02", 95.0), metric_row("2026-12-03", None)], NOW)
        store.record_okr_value(self.db, okr["id"], {"day": "2026-12-04", "value": 97})
        body = charts.okr_charts(self.db)
        entry = chart(body, f"okr-{okr['id']}")
        self.assertEqual(entry["better"], charts.HIGHER)
        self.assertEqual(entry["target"], 99)
        self.assertEqual([(p["day"], p["value"]) for p in entry["points"]],
                         [("2026-12-01", 91.0), ("2026-12-02", 95.0), ("2026-12-03", None), ("2026-12-04", 97.0)])
        self.assertEqual(entry["points"][1]["detail"]["jobs"], 10)
        self.assertIsNone(entry["points"][3]["detail"])
        self.assertNotIn(f"metric-{okr_rules.RUNNER_SUCCESS}", [e["key"] for e in body["charts"]])

    def test_a_hand_entered_value_wins_over_the_series_on_the_same_day(self):
        okr = store.create_okr(self.db, {"objective": "o", "key_result": "k", "target": 99, "target_date": "2027-03-31",
                                         "metric": okr_rules.RUNNER_SUCCESS})
        collectors.write_rows(self.db, "github_actions", [metric_row("2026-12-02", 95.0)], NOW)
        store.record_okr_value(self.db, okr["id"], {"day": "2026-12-02", "value": 96})
        entry = chart(charts.okr_charts(self.db), f"okr-{okr['id']}")
        self.assertEqual(entry["points"], [{"day": "2026-12-02", "value": 96.0, "detail": {"jobs": 10, "rule": "runner-caused only"}}])

    def test_direction_follows_baseline_then_the_series(self):
        lower = store.create_okr(self.db, {"objective": "o", "key_result": "Pickup", "target": 30, "baseline": 120,
                                           "target_date": "2027-03-31"})
        known = store.create_okr(self.db, {"objective": "o", "key_result": "Recover", "target": 60,
                                           "target_date": "2027-03-31", "metric": okr_rules.RECOVERY_MEAN})
        body = charts.okr_charts(self.db)
        self.assertEqual(chart(body, f"okr-{lower['id']}")["better"], charts.LOWER)
        self.assertEqual(chart(body, f"okr-{known['id']}")["better"], charts.LOWER)
        self.assertEqual(chart(body, f"okr-{known['id']}")["unit"], "s")

    def test_an_unknown_collected_series_still_gets_a_chart(self):
        collectors.write_rows(self.db, "demo", [metric_row("2026-12-01", 3.0, metric="new_series")], NOW)
        entry = chart(charts.okr_charts(self.db), "metric-new_series")
        self.assertEqual(entry["title"], "new_series")
        self.assertEqual(entry["points"][0]["value"], 3.0)


class StaleCollectorTest(unittest.TestCase):
    """A chart whose collector is failing or overdue says so, in the data and on the page."""

    def setUp(self):
        self.db = open_db()
        self.okr = store.create_okr(self.db, {"objective": "o", "key_result": "k", "target": 90, "unit": "%",
                                              "target_date": "2027-03-31", "metric": okr_rules.RUNNER_SUCCESS})

    def run_collector(self, now, error=None, job="github_actions", metric=okr_rules.RUNNER_SUCCESS):
        def collect(moment, read):
            if error:
                raise RuntimeError(error)
            return [metric_row(moment.strftime("%Y-%m-%d"), 97.0, metric)]

        entry = collectors.Job(job, 3600.0, collect)
        collectors.register(self.db, [entry], now)
        return collectors.run_job(self.db, threading.Lock(), entry, lambda: now)["status"]

    def entry(self, now, key=None):
        return chart(charts.okr_charts(self.db, now), key or f"okr-{self.okr['id']}")

    def card(self, entry):
        node = shutil.which("node")
        if node is None:
            self.skipTest("node is not installed")
        script = Path(__file__).with_name("okr_card.js")
        done = subprocess.run([node, str(script)], input=json.dumps({"charts": [entry]}), capture_output=True,
                              text=True, timeout=60)
        self.assertEqual(done.returncode, 0, done.stderr)
        return json.loads(done.stdout)

    def test_a_healthy_collector_leaves_its_chart_as_it_was(self):
        self.assertEqual(self.run_collector(NOW), "ok")
        entry = self.entry(NOW + timedelta(hours=1))
        self.assertIsNone(entry["stale"])
        page = self.card(entry)
        self.assertIn("✓ On target", page["card"])
        self.assertIn("✓ On target", page["tip"])
        self.assertIn("Latest: Fri, Dec 18, 2026", page["card"])
        self.assertNotIn("Not up to date", page["card"])
        self.assertNotIn("not up to date", page["updated"])

    def test_a_failing_collector_marks_its_chart(self):
        self.run_collector(NOW - timedelta(days=3))
        self.assertEqual(self.run_collector(NOW, error="boom"), "failed")
        entry = self.entry(NOW)
        self.assertEqual(entry["stale"], {"reason": "failing", "last_success_at": "2026-12-15T12:00:00+00:00"})
        page = self.card(entry)
        self.assertIn("Not up to date", page["card"])
        self.assertIn("Last value: Tue, Dec 15, 2026", page["card"])
        self.assertIn("failed on its last run", page["card"])
        self.assertIn("1 of 1 charts not up to date", page["updated"])
        for text in page.values():
            self.assertNotIn("On target", text)
            self.assertNotIn("Latest:", text)

    def test_a_failure_counts_even_when_the_last_success_is_recent(self):
        self.run_collector(NOW - timedelta(hours=1))
        self.run_collector(NOW, error="boom")
        self.assertEqual(self.entry(NOW)["stale"]["reason"], "failing")

    def test_a_retry_in_progress_still_counts_as_failing_until_it_succeeds(self):
        self.run_collector(NOW - timedelta(hours=1), error="boom")
        with self.db:
            self.db.execute("UPDATE collector_jobs SET last_status = 'running'")
        self.assertEqual(self.entry(NOW)["stale"], {"reason": "failing", "last_success_at": None})
        self.assertIn("No value collected yet", self.card(self.entry(NOW))["card"])
        self.run_collector(NOW)
        self.assertIsNone(self.entry(NOW)["stale"])

    def test_an_overdue_collector_marks_its_chart(self):
        self.run_collector(NOW - timedelta(days=4))
        entry = self.entry(NOW)
        self.assertEqual(entry["stale"]["reason"], "overdue")
        page = self.card(entry)
        self.assertIn("Last value: Mon, Dec 14, 2026", page["card"])
        self.assertIn("has missed its runs", page["card"])
        self.assertNotIn("On target", page["card"] + page["tip"])

    def test_only_the_charts_of_the_stopped_collector_are_marked(self):
        self.run_collector(NOW, error="boom")
        self.run_collector(NOW, job="demo", metric="new_series")
        body = charts.okr_charts(self.db, NOW)
        marked = {entry["metric"] for entry in body["charts"] if entry["stale"]}
        self.assertEqual(marked, set(collectors.JOB_METRICS["github_actions"]))
        self.run_collector(NOW, error="boom", job="demo", metric="new_series")
        self.assertEqual(self.entry(NOW, "metric-new_series")["stale"]["reason"], "failing")

    def test_an_okr_without_a_series_is_never_marked(self):
        hand = store.create_okr(self.db, {"objective": "o", "key_result": "k", "target": 1, "target_date": "2027-03-31"})
        self.run_collector(NOW, error="boom")
        self.assertIsNone(self.entry(NOW, f"okr-{hand['id']}")["stale"])


class OkrPageTest(ServerCase):
    def raw(self, path):
        with urllib.request.urlopen(f"http://127.0.0.1:{self.port}{path}") as response:
            return response.status, response.headers, response.read()

    def test_the_page_shell_and_its_assets_load_without_a_token(self):
        for path, kind in (("/okr", "text/html"), ("/okr/app.js", "text/javascript"), ("/okr/app.css", "text/css")):
            status, headers, payload = self.raw(path)
            self.assertEqual(status, 200)
            self.assertTrue(headers["Content-Type"].startswith(kind))
            self.assertIn("script-src 'self'", headers["Content-Security-Policy"])
            self.assertEqual(headers["X-Content-Type-Options"], "nosniff")
            self.assertGreater(len(payload), 100)

    def test_the_page_holds_no_inline_script(self):
        _, _, payload = self.raw("/okr")
        self.assertNotIn(b"<script>", payload)
        self.assertIn(b'src="/okr/app.js"', payload)

    def test_okr_with_a_slash_redirects_to_the_page(self):
        with urllib.request.urlopen(f"http://127.0.0.1:{self.port}/okr/") as response:
            self.assertEqual(response.status, 200)
            self.assertTrue(response.geturl().endswith("/okr"))

    def test_chart_data_lists_okrs_with_their_values(self):
        status, okr = self.post("/okrs", {"objective": "Fast CI", "key_result": "CI per PR", "unit": "min",
                                          "target": 10, "baseline": 20, "target_date": "2027-03-31"})
        self.assertEqual(status, 201)
        self.post(f"/okrs/{okr['id']}/values", {"day": "2026-12-18", "value": 14})
        status, body = self.get("/okr/data")
        self.assertEqual(status, 200)
        entry = chart(body, f"okr-{okr['id']}")
        self.assertEqual(entry["points"], [{"day": "2026-12-18", "value": 14.0, "detail": None}])
        self.assertEqual(entry["better"], charts.LOWER)


if __name__ == "__main__":
    unittest.main()
