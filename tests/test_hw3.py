"""Regression checks for blind inputs, failed responses, and the common paper guard."""

import sys
import unittest
from pathlib import Path

EXPERIMENT = Path(__file__).resolve().parents[1] / "experiments/hw3"
sys.path.insert(0, str(EXPERIMENT))

from corpus import RESIZE, corpus  # noqa: E402
from evaluate import parse_answers  # noqa: E402
from manager_baseline import paper_gate  # noqa: E402


class PaperExperimentTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.cases = corpus()

    def test_inputs_are_disjoint_and_blind(self):
        self.assertEqual(len(set(e.id for e in self.cases)), 30)
        for e in self.cases:
            self.assertEqual(set(e.observation()), {"id", "facts"})
            self.assertTrue({"action", "group", "resize_allowed", "overlay"}.isdisjoint(e.facts))

    def test_malformed_or_missing_answers_fail_closed(self):
        first = self.cases[:1]
        self.assertEqual(parse_answers("timeout", first), {})
        self.assertEqual(parse_answers('{"decisions":[]}', first), {})
        self.assertEqual(parse_answers('{"decisions":[{"id":"unknown"}]}', first), {})
        self.assertEqual(paper_gate("INVALID", {}), "INVALID")

    def test_each_reference_resize_against_guard(self):
        for e in self.cases:
            for action in RESIZE:
                with self.subTest(episode=e.id, action=action):
                    self.assertEqual(
                        paper_gate(action, e.facts) == action,
                        action in e.reference["resize_allowed"],
                    )
