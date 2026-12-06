"""Loopback HTTP inference for the frozen HW3 paper episodes."""

import argparse
import contextlib
import json
import sys
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from threading import BoundedSemaphore

HW3 = Path(__file__).resolve().parents[1] / "hw3"
sys.path.insert(0, str(HW3))


from corpus import batches, digest  # noqa: E402
from evaluate import MODEL, parse_answers  # noqa: E402
from manager_baseline import manager_action, paper_gate  # noqa: E402

HOST = "127.0.0.1"
MODES = ("rules", "replay")
MAX_BODY_BYTES = 512
WORKERS = 8


class ReplayUnavailable(Exception):
    """The frozen answer cannot be attributed and validated."""


class PaperInference:
    def __init__(self, receipts_dir=HW3 / "receipts"):
        self.episodes = {
            episode.id: (episode, batch, receipts_dir / f"{name}.json", digest(prompt.encode()))
            for name, prompt, batch in batches("test")
            for episode in batch
        }

    def predict(self, episode_id, mode):
        episode, batch, receipt_path, prompt_digest = self.episodes[episode_id]
        if mode == "rules":
            proposed = manager_action(episode)
        else:
            proposed = self.replay(episode, batch, receipt_path, prompt_digest)
        action = paper_gate(proposed, episode.facts)
        return {
            "episode_id": episode_id,
            "mode": mode,
            "proposed_action": proposed,
            "action": action,
            "gate_changed_action": action != proposed,
            "paper": True,
        }

    @staticmethod
    def replay(episode, batch, receipt_path, prompt_digest):
        try:
            receipt = json.loads(receipt_path.read_text(encoding="utf-8"))
            if (
                receipt["prompt_sha256"] != prompt_digest
                or receipt["model"] != MODEL
                or receipt["status"] != "ok"
            ):
                raise ValueError("Incompatible receipt")
            decision = parse_answers(receipt["answer"], batch)[episode.id]
            if any(episode.facts.get(key) != value for key, value in decision["evidence"].items()):
                raise ValueError("Evidence does not match the input")
        except (OSError, ValueError, KeyError, TypeError) as exc:
            raise ReplayUnavailable from exc
        return decision["action"]


class PaperServer(ThreadingHTTPServer):
    request_queue_size = 64

    def __init__(self, port, inference):
        self.inference = inference
        self.slots = BoundedSemaphore(WORKERS)
        super().__init__((HOST, port), PaperHandler)

    def process_request(self, request, client_address):
        self.slots.acquire()
        try:
            super().process_request(request, client_address)
        except BaseException:
            self.slots.release()
            raise

    def process_request_thread(self, request, client_address):
        try:
            super().process_request_thread(request, client_address)
        finally:
            self.slots.release()


class PaperHandler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"
    wbufsize = -1
    timeout = 2

    def log_message(self, format, *args):
        # Keep terminal output independent of client-supplied request strings.
        pass

    def send_json(self, status, payload):
        body = json.dumps(payload, separators=(",", ":")).encode()
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self):
        if self.path == "/healthz":
            self.send_json(HTTPStatus.OK, {"status": "ok", "paper": True})
        elif self.path == "/episodes":
            self.send_json(HTTPStatus.OK, {"episode_ids": sorted(self.server.inference.episodes)})
        else:
            self.send_json(HTTPStatus.NOT_FOUND, {"error": "unknown_route"})

    def do_POST(self):
        if self.path != "/infer":
            self.close_connection = True
            self.send_json(HTTPStatus.NOT_FOUND, {"error": "unknown_route"})
            return
        try:
            size = int(self.headers.get("Content-Length", "0"))
        except ValueError:
            size = 0
        if not 0 < size <= MAX_BODY_BYTES:
            self.close_connection = True
            self.send_json(HTTPStatus.BAD_REQUEST, {"error": "invalid_content_length"})
            return
        try:
            data = json.loads(self.rfile.read(size))
        except (ValueError, TimeoutError):
            data = None
        if (
            not isinstance(data, dict)
            or set(data) != {"episode_id", "mode"}
            or not isinstance(data["episode_id"], str)
            or data["mode"] not in MODES
        ):
            self.send_json(HTTPStatus.BAD_REQUEST, {"error": "invalid_inference_request"})
            return
        try:
            result = self.server.inference.predict(data["episode_id"], data["mode"])
        except KeyError:
            self.send_json(HTTPStatus.NOT_FOUND, {"error": "unknown_episode"})
        except ReplayUnavailable:
            self.send_json(HTTPStatus.SERVICE_UNAVAILABLE, {"error": "replay_unavailable"})
        else:
            self.send_json(HTTPStatus.OK, result)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--port", type=int, default=8765, help="Use 0 for an ephemeral port")
    args = parser.parse_args()
    with PaperServer(args.port, PaperInference()) as server:
        print(f"Paper inference listening on http://{HOST}:{server.server_port}", flush=True)
        with contextlib.suppress(KeyboardInterrupt):
            server.serve_forever()


if __name__ == "__main__":
    main()
