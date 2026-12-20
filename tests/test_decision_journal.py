"""Offline daily collection, acceptance and subsequent review of a decision."""

from __future__ import annotations

import hashlib
import io
import json
import stat
import subprocess
import tempfile
import unittest
from contextlib import redirect_stderr, redirect_stdout
from datetime import timedelta
from pathlib import Path
from unittest.mock import patch

from test_daily_capture import NOW, encode, sample

from invest_agent.cli import main
from invest_agent.decision_journal import read_prior, save_decision
from invest_agent.history import MOSCOW, archive_input, load_history
from invest_agent.paper import VERSION

ACCOUNT = "private-fixture-account"
TOMORROW = NOW + timedelta(days=1)


def observation(now=NOW, due=()):
    return {
        **sample(now),
        "account_ref": ACCOUNT,
        "opportunity_review": {"global_constraints": ["PORTFOLIO_REVIEW"]},
        "paper": {
            "mode": "research_only",
            "version": VERSION,
            "due": list(due),
            "trial": None,
            "outcome": None,
        },
    }


def hypothesis(check=TOMORROW, reviews=()):
    return {
        "thesis": "Сохранить деньги до проверки риска.",
        "alternative": "Более защитный выпуск.",
        "invalidate_if": "Появится подтверждённое преимущество после издержек.",
        "check_on": check.astimezone(MOSCOW).date().isoformat(),
        "reviews": list(reviews),
    }


class DecisionJournalTests(unittest.TestCase):
    def setUp(self):
        project = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.root = project / ".local" / "portfolio-history"
        self.memo = project / "memo.md"
        self.memo.write_text("Сохраняем деньги.", encoding="utf-8")
        self.note = project / "note.json"
        self.note.write_bytes(encode(hypothesis()))
        self.note.chmod(0o600)
        for module in ("cli", "daily_capture"):
            self.enterContext(patch(f"invest_agent.{module}.PROJECT_ROOT", project))
        self.enterContext(
            patch("invest_agent.cli._configured_path_from_local_env", side_effect=AssertionError)
        )
        self.run = self.enterContext(patch("invest_agent.daily_capture.subprocess.run"))
        self.clock = self.enterContext(patch("invest_agent.daily_capture._now", return_value=NOW))
        self.cli_datetime = self.enterContext(patch("invest_agent.cli.datetime"))
        self.cli_datetime.now.return_value = NOW

    def invoke(self, *args, expected=0):
        out, err = io.StringIO(), io.StringIO()
        with redirect_stdout(out), redirect_stderr(err):
            code = main(list(args))
        self.assertEqual(code, expected, err.getvalue())
        self.assertNotIn(ACCOUNT, out.getvalue() + err.getvalue())
        return json.loads(out.getvalue()) if out.getvalue() else None

    def collect(self, data, now=NOW):
        self.clock.return_value = self.cli_datetime.now.return_value = now
        self.run.return_value = subprocess.CompletedProcess([], 0, encode(data), b"")
        result = self.invoke("daily-capture")
        self.assertEqual(result["status"], "captured")
        self.assertEqual(
            self.run.call_args.args[0][-4:], ["recommend", "--format", "json", "--paper"]
        )
        return Path(result["files"]["recommendation"])

    def accept(self, path, *, expected=0):
        return self.invoke(
            "history-report",
            "--input",
            str(path),
            "--report",
            str(self.memo),
            "--decision",
            str(self.note),
            expected=expected,
        )

    def test_two_accepted_days_review_only_when_due_and_close_unknown_with_evidence(self):
        day_one = observation()
        path = self.collect(day_one)
        first = self.accept(path)
        self.assertEqual(first["status"], "success")
        digest = hashlib.sha256(path.read_bytes()).hexdigest()
        self.assertEqual(first["recommendation_sha256"], digest)
        entry = Path(first["files"]["decision"])
        self.assertEqual(hashlib.sha256(entry.read_bytes()).hexdigest(), first["decision_sha256"])
        self.assertEqual(stat.S_IMODE(entry.stat().st_mode), 0o600)
        for name in ("decision.json", "summary.json", "run.json"):
            self.assertNotIn(ACCOUNT.encode(), (entry.parent / name).read_bytes())
        self.assertEqual(read_prior(self.root, day_one, NOW), ([], None))
        due, prior = read_prior(self.root, day_one, NOW + timedelta(hours=1))
        self.assertEqual(due, [])
        self.assertEqual(prior["scope"], hashlib.sha256(ACCOUNT.encode()).hexdigest())
        self.assertEqual(prior["id"], digest)
        self.assertEqual(prior["paper_version"], VERSION)
        self.assertEqual(prior["constraints"], ["PORTFOLIO_REVIEW"])
        self.assertEqual(prior["thesis"], hypothesis()["thesis"])
        due, _ = read_prior(self.root, day_one, TOMORROW)
        self.assertEqual([row["id"] for row in due], [digest])
        self.assertNotIn("scope", due[0])
        day_two = observation(TOMORROW, due)
        day_two["paper"]["outcome"] = {"status": "unknown", "reason": "unverified_exit"}
        second_path = self.collect(day_two, TOMORROW)
        review = {"id": digest, "result": "unknown", "evidence": "Нет подтверждённой цены выхода."}
        self.note.write_bytes(encode(hypothesis(TOMORROW + timedelta(days=7), [review])))
        second = self.accept(second_path)
        self.assertEqual(second["status"], "success")
        due, latest = read_prior(self.root, day_two, TOMORROW + timedelta(days=1))
        self.assertEqual(due, [])
        self.assertEqual(latest["reviews"], [review])
        self.assertEqual(latest["outcome"], day_two["paper"]["outcome"])
        self.assertEqual(len(load_history(self.root)), 2)
        self.assertEqual(self.run.call_count, 2)

    def test_retry_uses_the_same_accepted_archive_and_never_reruns_collection(self):
        path = self.collect(observation())
        first = self.accept(path)
        retry = self.accept(path)
        self.assertTrue(retry["already_archived"])
        self.assertTrue(Path(retry["directory"]).samefile(first["directory"]))
        self.assertEqual(self.invoke("daily-capture", expected=1)["status"], "already_started")
        self.assertEqual(len(list(self.root.glob("*/decision.json"))), 1)
        self.assertEqual(len(load_history(self.root)), 1)
        self.run.assert_called_once()

    def test_other_account_failed_archive_and_future_notes_are_excluded(self):
        source = observation()
        result = self.accept(self.collect(source))
        foreign = {**source, "account_ref": "other-fixture-account"}
        self.assertEqual(read_prior(self.root, foreign, TOMORROW), ([], None))
        self.assertEqual(read_prior(self.root, source, NOW - timedelta(seconds=1)), ([], None))
        with self.assertRaises(ValueError):
            read_prior(self.root, {**source, "account_ref": ""}, TOMORROW)
        manifest = Path(result["directory"]) / "run.json"
        manifest.write_bytes(encode({**json.loads(manifest.read_bytes()), "status": "failed"}))
        self.assertEqual(read_prior(self.root, source, TOMORROW), ([], None))
        self.assertEqual(load_history(self.root), [])

    def test_missing_or_changed_decision_cannot_silently_reset_the_trial(self):
        captured = self.collect(observation())
        result = self.accept(captured)
        path = Path(result["files"]["decision"])
        path.write_bytes(encode({**json.loads(path.read_bytes()), "thesis": "Замена."}))
        with self.assertRaises(ValueError):
            read_prior(self.root, observation(), TOMORROW)
        with self.assertRaises(ValueError):
            archive_input(captured, self.root, now=NOW, report_md="Отчёт", decision=self.note)
        path.unlink()
        with self.assertRaises(ValueError):
            read_prior(self.root, observation(), TOMORROW)

    def test_prior_is_bound_to_original_recommendation_bytes_and_their_account(self):
        source = observation()
        result = self.accept(self.collect(source))
        directory = Path(result["directory"])
        body = directory / "recommendation.json"
        original = body.read_bytes()
        body.write_bytes(encode({**source, "account_ref": "another-account"}))
        with self.assertRaises(ValueError):
            read_prior(self.root, source, TOMORROW)
        body.write_bytes(original)
        path = directory / "decision.json"
        manifest = directory / "run.json"
        replaced = {
            **json.loads(path.read_bytes()),
            "scope": hashlib.sha256(b"foreign").hexdigest(),
        }
        path.write_bytes(encode(replaced))
        run = json.loads(manifest.read_bytes())
        run["decision_sha256"] = hashlib.sha256(path.read_bytes()).hexdigest()
        manifest.write_bytes(encode(run))
        with self.assertRaises(ValueError):
            read_prior(self.root, {**source, "account_ref": "foreign"}, TOMORROW)

    def test_failed_or_modified_collection_and_copied_body_cannot_be_accepted(self):
        path = self.collect(observation())
        copied = self.root.parent / "copy.json"
        copied.write_bytes(path.read_bytes())
        manifest = path.with_name("run.json")
        original = manifest.read_bytes()
        manifest.write_bytes(encode({**json.loads(original), "status": "failed"}))
        with self.assertRaises(ValueError):
            archive_input(path, self.root, now=NOW, report_md="Отчёт", decision=self.note)
        manifest.write_bytes(original)
        path.write_bytes(path.read_bytes() + b" ")
        with self.assertRaises(ValueError):
            archive_input(path, self.root, now=NOW, report_md="Отчёт", decision=self.note)
        with self.assertRaises(ValueError):
            archive_input(copied, self.root, now=NOW, report_md="Отчёт")
        self.assertEqual(load_history(self.root), [])
        self.run.assert_called_once()

    def test_incomplete_or_sensitive_note_rejected_before_publication_then_corrected_offline(self):
        path = self.collect(observation())
        self.note.write_bytes(encode({"thesis": "Не указаны условия проверки"}))
        self.accept(path, expected=2)
        for fields in (
            {"thesis": "  "},
            {"check_on": 20261221},
            {"check_on": NOW.astimezone(MOSCOW).date().isoformat()},
            {"thesis": "https://example.invalid/path?query=private"},
            {"quantity": 3},
        ):
            self.note.write_bytes(encode({**hypothesis(), **fields}))
            with self.assertRaises(ValueError):
                archive_input(path, self.root, now=NOW, report_md="Отчёт", decision=self.note)
        self.assertEqual(list(self.root.glob("*/run.json")), [])
        self.note.write_bytes(encode(hypothesis()))
        self.assertEqual(self.accept(path)["status"], "success")
        self.run.assert_called_once()

    def test_save_requires_exactly_one_review_per_due_id_and_refuses_overwrite(self):
        target = self.root.parent.parent
        prior = hashlib.sha256(b"first").hexdigest()
        source = observation(due=[{"id": prior}])
        digest = hashlib.sha256(encode(source)).hexdigest()
        review = {"id": prior, "result": "refuted", "evidence": "Риск снизился."}
        for reviews in (
            [],
            [review, review],
            [{**review, "id": "not-due"}],
            [{**review, "id": [prior]}],
            [{**review, "result": ["unknown"]}],
            [{**review, "result": "unknown", "evidence": " "}],
            [{**review, "result": "unsupported-label"}],
        ):
            with self.assertRaises(ValueError):
                save_decision(target, source, digest, hypothesis(reviews=reviews))
            self.assertFalse((target / "decision.json").exists())
        note = hypothesis(reviews=[review])
        saved = save_decision(target, source, digest, note)
        self.assertEqual(saved, hashlib.sha256((target / "decision.json").read_bytes()).hexdigest())
        with self.assertRaises(FileExistsError):
            save_decision(target, source, digest, note)
