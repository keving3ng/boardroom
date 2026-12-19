import json
import threading
import unittest
import urllib.error
import urllib.request
from typing import Any

from boardroom.server import build_server


class HealthRoutesTest(unittest.TestCase):
    def setUp(self) -> None:
        self.server = build_server(":memory:", 0)
        self.port = self.server.server_address[1]
        threading.Thread(target=self.server.serve_forever, daemon=True).start()

    def tearDown(self) -> None:
        self.server.shutdown()
        self.server.server_close()

    def get(self, path: str) -> tuple[int, Any]:
        return self.request(path)

    def post(self, path: str, body: Any) -> tuple[int, Any]:
        return self.request(path, json.dumps(body).encode("utf-8"))

    def request(self, path: str, data: bytes | None = None) -> tuple[int, Any]:
        url = f"http://127.0.0.1:{self.port}{path}"
        request = urllib.request.Request(url, data=data, headers={"Content-Type": "application/json"})
        try:
            with urllib.request.urlopen(request) as response:
                return response.status, json.loads(response.read())
        except urllib.error.HTTPError as error:
            return error.code, json.loads(error.read())

    def test_healthz_is_ok_while_the_process_runs(self) -> None:
        self.assertEqual(self.get("/healthz"), (200, {"status": "ok"}))

    def test_readyz_is_ready_once_the_schema_is_in_place(self) -> None:
        self.assertEqual(self.get("/readyz"), (200, {"status": "ready"}))

    def test_unknown_path_is_not_found(self) -> None:
        self.assertEqual(self.get("/nope"), (404, {"error": "not_found"}))

    def test_decisions_can_be_created_and_listed(self) -> None:
        status, created = self.post("/decisions", {"title": "Keep SQLite", "decision": "Use SQLite", "decided_on": "2026-12-18"})
        self.assertEqual(status, 201)
        self.assertEqual(created["title"], "Keep SQLite")
        status, body = self.get("/decisions")
        self.assertEqual(status, 200)
        self.assertEqual([d["id"] for d in body["decisions"]], [created["id"]])

    def test_okrs_and_daily_values_can_be_created_and_listed(self) -> None:
        status, okr = self.post(
            "/okrs", {"objective": "Ship", "key_result": "Done per week", "target": 20, "target_date": "2027-03-31"}
        )
        self.assertEqual(status, 201)
        self.assertEqual(self.get("/okrs")[1]["okrs"][0]["target"], 20.0)
        values_path = f"/okrs/{okr['id']}/values"
        self.assertEqual(self.post(values_path, {"day": "2026-12-18", "value": 7})[0], 200)
        self.assertEqual(self.post(values_path, {"day": "2026-12-18", "value": 8})[0], 200)
        self.assertEqual(self.get(values_path), (200, {"values": [{"day": "2026-12-18", "value": 8.0}]}))

    def test_bad_input_is_rejected(self) -> None:
        self.assertEqual(self.post("/decisions", {"title": "No decision"})[0], 400)
        self.assertEqual(self.request("/okrs", b"{not json")[0], 400)
        self.assertEqual(self.post("/okrs/42/values", {"day": "2026-12-18", "value": 1}), (404, {"error": "okr_not_found"}))
        self.assertEqual(self.get("/okrs/42/values"), (404, {"error": "okr_not_found"}))
        self.assertEqual(self.post("/nope", {})[0], 404)


if __name__ == "__main__":
    unittest.main()
