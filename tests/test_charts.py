import unittest
import urllib.request
from datetime import datetime, timezone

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

    def test_chart_data_needs_a_boardroom_token(self):
        self.assertEqual(self.request("/okr/data", token=None)[0], 401)
        self.assertEqual(self.request("/okr/data", token="nope")[0], 401)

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
