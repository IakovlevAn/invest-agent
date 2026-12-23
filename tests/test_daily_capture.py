from __future__ import annotations

import hashlib
import json
import stat
import subprocess
import sys
import tempfile
import unittest
from datetime import UTC, datetime, timedelta
from pathlib import Path
from unittest.mock import patch

from test_history import payload

from invest_agent.daily_capture import capture_daily, read_verified_capture
from invest_agent.history import load_history

NOW = datetime(2026, 12, 19, 21, 30, tzinfo=UTC)  # 20 December in Moscow.


def sample(now=NOW):
    observed = now.isoformat()
    return {
        **payload(observed),
        "generated_at": observed,
        "sources": {"bcs_as_of": observed},
        "primary_action": "HOLD",
        "trade_gate": {"state": "RECOMMENDATION_ONLY", "orders_created": False},
    }


def encode(data):
    return json.dumps(data, ensure_ascii=False, indent=4).encode() + b"\n"


class DailyCaptureTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory())) / "portfolio-history"
        self.clock = self.enterContext(patch("invest_agent.daily_capture._now", return_value=NOW))
        self.run = self.enterContext(patch("invest_agent.daily_capture.subprocess.run"))
        self.run.return_value = subprocess.CompletedProcess([], 0, encode(sample()), b"")

    def test_exact_bytes_atomic_publish_once_across_three_moscow_days(self):
        for days in range(3):
            now = NOW + timedelta(days=days)
            self.clock.return_value = now
            data = encode({**sample(now), "note": "Пример" * (200_000 if not days else 1)})
            self.run.return_value = subprocess.CompletedProcess([], 0, data, b"")
            result = capture_daily(self.root)
            self.assertEqual(result["status"], "captured")
            self.assertEqual(result["exit_code"], 0)
            self.assertFalse(result["review_required"])
            self.assertFalse(result["history_report_run"])
            self.assertEqual(result["stdout_bytes"], len(data))
            self.assertEqual(result["recommendation_sha256"], hashlib.sha256(data).hexdigest())
            folder = Path(result["directory"])
            self.assertEqual(folder.name, f"2026-12-{20 + days}")
            self.assertEqual(folder.parent, self.root / "captures")
            self.assertEqual(stat.S_IMODE(folder.stat().st_mode), 0o700)
            self.assertEqual(
                {p.name for p in folder.iterdir()}, {"recommendation.json", "run.json"}
            )
            for path in folder.iterdir():
                self.assertEqual(stat.S_IMODE(path.stat().st_mode), 0o600)
            self.assertEqual(read_verified_capture(Path(result["files"]["recommendation"])), data)
            self.assertEqual(json.loads((folder / "run.json").read_bytes()), result)
            self.assertEqual(capture_daily(self.root)["status"], "already_started")
            self.assertEqual(self.run.call_count, days + 1)
            self.assertEqual(load_history(self.root), [])
        self.assertEqual(
            self.run.call_args.args[0],
            [
                sys.executable,
                "-B",
                "-m",
                "invest_agent.cli",
                "recommend",
                "--format",
                "json",
                "--paper",
            ],
        )
        self.assertTrue(self.run.call_args.kwargs["capture_output"])
        self.assertEqual(self.run.call_args.kwargs["stdin"], subprocess.DEVNULL)

    def test_parallel_attempt_sees_claim_before_the_child_starts(self):
        def while_running(*args, **kwargs):
            self.assertEqual(capture_daily(self.root)["status"], "already_started")
            self.assertFalse((self.root / "captures" / "2026-12-20").exists())
            return subprocess.CompletedProcess([], 0, encode(sample()), b"")

        self.run.side_effect = while_running
        self.assertEqual(capture_daily(self.root)["status"], "captured")
        self.run.assert_called_once()

    def test_source_limitations_require_review_without_exposing_errors(self):
        data = encode({**sample(), "data_failures": ["One noncritical source unavailable"]})
        self.run.return_value = subprocess.CompletedProcess([], 0, data, b"do-not-log-this")
        result = capture_daily(self.root)
        self.assertEqual(result["status"], "captured")
        self.assertTrue(result["review_required"])
        self.assertFalse(result["checks"]["stderr_empty"])
        self.assertEqual(result["checks"]["data_failures_count"], 1)
        self.assertEqual(read_verified_capture(Path(result["files"]["recommendation"])), data)
        self.assertNotIn("do-not-log-this", json.dumps(result))
        self.assertNotIn("One noncritical source unavailable", json.dumps(result))
        for file in Path(result["directory"]).iterdir():
            self.assertNotIn(b"do-not-log-this", file.read_bytes())

    def test_errors_keep_status_and_digest_but_never_retry_or_publish_unsafe_output(self):
        cases = [
            (2, encode(sample()), "RecommendationFailed"),
            (1, b"", "RecommendationFailed"),
            (0, b'{"value": "do-not-log-this', "InvalidJSON"),
            (0, b'{"value": NaN}', "InvalidJSON"),
            (0, encode(sample(NOW - timedelta(minutes=10))), "InvalidSnapshot"),
            (0, encode(sample(NOW + timedelta(minutes=10))), "InvalidSnapshot"),
            (0, encode({**sample(), "status": "failed"}), "InvalidSnapshot"),
            (0, encode({**sample(), "trade_gate": {}}), "InvalidSnapshot"),
            (0, encode({**sample(), "asset_dynamics": {"assets": []}}), "InvalidSnapshot"),
            (0, encode({**sample(), "decisions": []}), "InvalidSnapshot"),
            (0, encode({**sample(), "sources": {"bcs_as_of": "yesterday"}}), "InvalidSnapshot"),
            (0, encode({**sample(), "secret": "do-not-log-this"}), "InvalidSnapshot"),
            (0, encode({**sample(), "error": "Bearer do-not-log-this"}), "InvalidSnapshot"),
        ]
        for index, (code, raw, expected) in enumerate(cases):
            with self.subTest(case=index):
                root = self.root / str(index)
                self.run.return_value = subprocess.CompletedProcess(
                    [], code, raw, b"do-not-log-this"
                )
                result = capture_daily(root)
                self.assertEqual(result["status"], "failed")
                self.assertEqual(result["error_type"], expected)
                self.assertEqual(result["exit_code"], code)
                self.assertEqual(result["recommendation_sha256"], hashlib.sha256(raw).hexdigest())
                folder = Path(result["directory"])
                self.assertEqual(list(folder.iterdir()), [folder / "run.json"])
                self.assertNotIn(b"do-not-log-this", (folder / "run.json").read_bytes())
                self.assertEqual(capture_daily(root)["status"], "already_started")
                self.assertEqual(self.run.call_count, index + 1)
                with self.assertRaises(ValueError):
                    read_verified_capture(folder / "recommendation.json")

    def test_launch_failure_and_timeout_are_not_exit_zero(self):
        for index, exc in enumerate(
            [
                OSError("private details"),
                subprocess.TimeoutExpired("private details", 1, output=encode(sample())),
            ]
        ):
            with self.subTest(case=index):
                self.run.side_effect = exc
                result = capture_daily(self.root / str(index))
                self.assertEqual(result["status"], "failed")
                self.assertIsNone(result["exit_code"])
                self.assertFalse(result["checks"]["recommend_exit_code_confirmed_zero"])
                self.assertNotIn("private details", json.dumps(result))
                self.assertEqual(self.run.call_count, index + 1)

    def test_interrupted_write_retains_claim_and_excludes_partial_data(self):
        with patch("invest_agent.daily_capture._write", side_effect=OSError("disk full")):
            result = capture_daily(self.root)
        self.assertEqual(result["status"], "failed")
        self.assertIsNone(result["exit_code"])
        self.assertEqual(result["error_type"], "CaptureStorageError")
        self.assertFalse(Path(result["directory"]).exists())
        self.assertEqual(capture_daily(self.root)["status"], "already_started")
        self.run.assert_not_called()

    def test_interrupted_metadata_publish_preserves_collecting_claim(self):
        with patch("invest_agent.daily_capture._replace", side_effect=OSError("disk full")):
            result = capture_daily(self.root)
        self.assertEqual(result["status"], "failed")
        self.assertEqual(result["exit_code"], 0)
        self.assertEqual(result["error_type"], "CaptureStorageError")
        pending = self.root / "captures" / ".2026-12-20.pending"
        self.assertEqual(
            {path.name for path in pending.iterdir()}, {"recommendation.json", "run.json"}
        )
        claim = json.loads((pending / "run.json").read_bytes())
        self.assertEqual(claim["status"], "collecting")
        self.assertEqual(capture_daily(self.root)["status"], "already_started")
        self.run.assert_called_once()

    def test_abrupt_controller_interruption_preserves_redacted_claim(self):
        self.run.side_effect = KeyboardInterrupt
        with self.assertRaises(KeyboardInterrupt):
            capture_daily(self.root)
        pending = self.root / "captures" / ".2026-12-20.pending"
        self.assertEqual({path.name for path in pending.iterdir()}, {"run.json"})
        claim = json.loads((pending / "run.json").read_bytes())
        self.assertEqual(claim["status"], "collecting")
        self.assertIsNone(claim["exit_code"])
        self.assertFalse(claim["history_report_run"])
        self.assertEqual(
            claim["files"]["run"], str(self.root / "captures" / "2026-12-20" / "run.json")
        )
        self.assertEqual(capture_daily(self.root)["status"], "already_started")
        self.run.assert_called_once()

    def test_reject_modified_expired_or_incomplete_capture(self):
        result = capture_daily(self.root)
        path = Path(result["files"]["recommendation"])
        self.clock.return_value = NOW + timedelta(hours=3)
        with self.assertRaises(ValueError):
            read_verified_capture(path)
        self.clock.return_value = NOW
        path.write_bytes(encode(sample()) + b" ")
        with self.assertRaises(ValueError):
            read_verified_capture(path)
        path.write_bytes(encode(sample()))
        meta = Path(result["files"]["run"])
        for overrides in (
            {"exit_code": 2},
            {"exit_code": False},
            {"exit_code": 0.0},
            {"status": "failed"},
            {"error_type": "Timeout"},
            {"checks": {}},
            {"review_required": True},
        ):
            meta.write_bytes(encode({**result, **overrides}))
            with self.assertRaises(ValueError):
                read_verified_capture(path)
        meta.write_bytes(encode(result))
        path.chmod(0o644)
        with self.assertRaises(ValueError):
            read_verified_capture(path)
        self.run.assert_called_once()

    def test_pending_folder_cannot_be_read_even_after_all_bytes_were_written(self):
        result = capture_daily(self.root)
        published = Path(result["directory"])
        pending = published.rename(published.with_name(".2026-12-20.pending"))
        with patch("invest_agent.daily_capture._private_bytes") as read:
            with self.assertRaises(ValueError):
                read_verified_capture(pending / "recommendation.json")
            read.assert_not_called()
        self.assertEqual(capture_daily(self.root)["status"], "already_started")
        self.run.assert_called_once()

    def test_refuse_symlink_before_launch(self):
        self.root.mkdir()
        (self.root / "captures").symlink_to(self.root.parent, target_is_directory=True)
        self.assertEqual(capture_daily(self.root)["status"], "failed")
        self.run.assert_not_called()
