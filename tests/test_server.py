import json
import threading
import unittest
import urllib.error
import urllib.request

from boardroom.server import build_server


class HealthRoutesTest(unittest.TestCase):
    def setUp(self) -> None:
        self.server = build_server(":memory:", 0)
        self.port = self.server.server_address[1]
        threading.Thread(target=self.server.serve_forever, daemon=True).start()

    def tearDown(self) -> None:
        self.server.shutdown()
        self.server.server_close()

    def get(self, path: str) -> tuple[int, dict[str, str]]:
        url = f"http://127.0.0.1:{self.port}{path}"
        try:
            with urllib.request.urlopen(url) as response:
                return response.status, json.loads(response.read())
        except urllib.error.HTTPError as error:
            return error.code, json.loads(error.read())

    def test_healthz_is_ok_while_the_process_runs(self) -> None:
        self.assertEqual(self.get("/healthz"), (200, {"status": "ok"}))

    def test_readyz_is_ready_once_the_schema_is_in_place(self) -> None:
        self.assertEqual(self.get("/readyz"), (200, {"status": "ready"}))

    def test_unknown_path_is_not_found(self) -> None:
        self.assertEqual(self.get("/nope"), (404, {"error": "not_found"}))


if __name__ == "__main__":
    unittest.main()
