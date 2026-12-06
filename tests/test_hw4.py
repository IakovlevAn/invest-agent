"""Check the real loopback HTTP contract against HW3 and invalid receipts."""

import json
import shutil
import sys
import tempfile
import threading
import unittest
from http.client import HTTPConnection
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "experiments" / "hw4"))
from bench import oracle  # noqa: E402
from serve import HW3, PaperInference, PaperServer  # noqa: E402


class PaperHTTPTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        temp = tempfile.TemporaryDirectory()
        cls.addClassCleanup(temp.cleanup)
        cls.receipts = Path(temp.name) / "receipts"
        shutil.copytree(HW3 / "receipts", cls.receipts)
        cls.server = PaperServer(0, PaperInference(cls.receipts))
        cls.addClassCleanup(cls.server.server_close)
        worker = threading.Thread(target=cls.server.serve_forever)
        worker.start()
        cls.addClassCleanup(worker.join)
        cls.addClassCleanup(cls.server.shutdown)

    def request(self, method, path, body=None):
        connection = HTTPConnection("127.0.0.1", self.server.server_port, timeout=2)
        try:
            connection.request(method, path, body)
            response = connection.getresponse()
            return response.status, json.loads(response.read())
        finally:
            connection.close()

    def predict(self, episode_id, mode):
        return self.request("POST", "/infer", json.dumps({"episode_id": episode_id, "mode": mode}))

    def test_both_modes_match_all_twenty_frozen_episodes(self):
        expected = oracle()
        self.assertEqual(self.request("GET", "/healthz"), (200, {"status": "ok", "paper": True}))
        self.assertEqual(
            self.request("GET", "/episodes"),
            (200, {"episode_ids": sorted(row["episode_id"] for row in expected["rules"])}),
        )
        self.assertEqual(sum(row["gate_changed_action"] for row in expected["rules"]), 5)
        for mode, rows in expected.items():
            self.assertEqual(len(rows), 20)
            for row in rows:
                with self.subTest(mode=mode, episode=row["episode_id"]):
                    self.assertEqual(self.predict(row["episode_id"], mode), (200, row))

    def test_reuses_connection_between_requests(self):
        connection = HTTPConnection("127.0.0.1", self.server.server_port, timeout=2)
        try:
            connection.request("GET", "/healthz")
            self.assertEqual(connection.getresponse().read(), b'{"status":"ok","paper":true}')
            original_socket = connection.sock
            self.assertIsNotNone(original_socket)
            connection.request("GET", "/episodes")
            response = connection.getresponse()
            self.assertEqual(response.status, 200)
            self.assertEqual(len(json.loads(response.read())["episode_ids"]), 20)
            self.assertIs(connection.sock, original_socket)
        finally:
            connection.close()

    def test_bad_requests(self):
        episode_id = next(iter(self.server.inference.episodes))
        self.assertEqual(self.predict("unknown", "rules"), (404, {"error": "unknown_episode"}))
        for status, body in (
            (400, "{"),
            (400, json.dumps({"episode_id": episode_id, "mode": "unknown"})),
            (400, json.dumps({"episode_id": episode_id, "mode": "rules", "facts": {}})),
        ):
            with self.subTest(body=body):
                self.assertEqual(
                    self.request("POST", "/infer", body),
                    (status, {"error": "invalid_inference_request"}),
                )
        self.assertEqual(
            self.request("POST", "/infer", "x" * 513),
            (400, {"error": "invalid_content_length"}),
        )

    def test_missing_and_invalid_replay_fail_closed(self):
        episode_id, (_, _, receipt_path, _) = next(iter(self.server.inference.episodes.items()))
        original = receipt_path.read_text()
        expected = (503, {"error": "replay_unavailable"})
        try:
            receipt_path.unlink()
            self.assertEqual(self.predict(episode_id, "replay"), expected)
            self.assertEqual(self.predict(episode_id, "rules")[0], 200)

            for patch in (
                {"prompt_sha256": "wrong"},
                {"model": "wrong"},
                {"answer": '{"decisions": []}'},
            ):
                with self.subTest(patch=patch):
                    receipt_path.write_text(json.dumps({**json.loads(original), **patch}))
                    self.assertEqual(self.predict(episode_id, "replay"), expected)
        finally:
            receipt_path.write_text(original)
