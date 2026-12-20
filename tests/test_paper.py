"""Offline checks for independent virtual alternatives. Never load a broker session."""

import json
import tempfile
import unittest
from copy import deepcopy
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from invest_agent.paper import VERSION, advance, compare, daily_paper

NOW = datetime(2026, 12, 21, 8, 0, tzinfo=UTC)
CAPITAL = Decimal("3200")
A, B = "RU000A000001", "RU000A000002"


def quote(now=NOW, **overrides):
    return {
        "status": "ok",
        "board": "TQCB",
        "lot_units": 2,
        "face_rub": "500",
        "bid_lots": 4,
        "ask_lots": 3,
        "max_buy_lots": 3,
        "bid_lot_rub": "999",
        "ask_lot_rub": "1000",
        "accrued_rub": "5",
        "received_at": now.isoformat(),
        "quote_received_at": now.isoformat(),
        "observed_at": now.isoformat(),
        **overrides,
    }


def row(isin, annual, stress):
    return {
        "isin": isin,
        "standalone_capacity": {"max_units": 6, "conditional_on_review": False},
        "constraints": [],
        "settlement": "T1",
        "units": 2,
        "duration_days": "200",
        "round_trip_spread_rub": "1",
        "dirty_lot_rub": "1000",
        "market_yield_percent": annual,
        "added_credit_stress_rub": stress,
    }


class PaperTests(unittest.TestCase):
    def setUp(self):
        self.review = {
            "new_issue_comparisons": [row(A, "22", "70")],
            "held_issue_comparisons": [row(B, "17", "40")],
            "global_constraints": [],
        }
        self.quotes = {A: quote(), B: quote()}
        self.terms = {
            key: {
                "face": "500",
                "maturity": NOW.date() + timedelta(days=300),
                "coupon": NOW.date() + timedelta(days=8),
                "offer": None,
                "yield_basis": "к погашению 2027-10-17",
                "security_source": "https://example.test/",
            }
            for key in (A, B)
        }

    def compare(self, capital=CAPITAL):
        return compare(self.review, self.quotes, self.terms, capital, NOW, 60)

    def opened(self):
        trial, outcome = advance(None, self.compare(), {}, NOW, 60)
        self.assertIsNone(outcome)
        # Re-read the same serialization used by private archives.
        return {"paper_version": VERSION, "trial": json.loads(json.dumps(trial, default=str))}

    def test_comparison_has_one_budget_per_leg_and_no_stress_as_expected_loss(self):
        original = deepcopy(self.review)
        result = self.compare()
        self.assertEqual(self.review, original)
        self.assertEqual(result["status"], "eligible")
        pair = result["comparison"]
        self.assertEqual(pair["capital_rub"], CAPITAL)
        self.assertEqual(pair["cash_pnl_rub"], 0)
        self.assertEqual(pair["extra_stress_rub"], 90)
        self.assertTrue(0 < pair["premium_vs_lower_stress_rub"] < 5)
        for leg in (pair["yield_leader"], pair["lower_stress"]):
            self.assertEqual(leg["entry_debit_rub"], 3003)
            self.assertEqual(leg["uninvested_rub"], 197)
            self.assertEqual(leg["units"], 6)
            self.assertGreater(leg["break_even_bid_per_lot_rub"], 1002)
        self.quotes[A]["bid_lots"] = 1
        self.assertEqual(self.compare()["comparison"]["yield_leader"]["lots"], 1)
        self.assertEqual(self.compare(1000)["status"], "unavailable")

    def test_stress_premium_can_disappear_after_spread(self):
        self.quotes[A]["bid_lot_rub"] = "985"
        self.review["new_issue_comparisons"][0]["round_trip_spread_rub"] = "15"
        pair = self.compare()["comparison"]
        self.assertLess(pair["premium_vs_lower_stress_rub"], 0)
        self.assertEqual(pair["extra_loss_to_erase_advantage_rub"], 0)

    def test_portfolio_pause_is_research_only_even_with_quotes(self):
        self.review["global_constraints"] = ["PORTFOLIO_REVIEW"]
        for group in ("new_issue_comparisons", "held_issue_comparisons"):
            self.review[group][0]["constraints"] = ["PORTFOLIO_REVIEW"]
            self.review[group][0]["standalone_capacity"]["conditional_on_review"] = True
        result = self.compare()
        self.assertEqual(result["status"], "conditional")
        self.assertEqual(advance(None, result, self.quotes, NOW, 60), (None, None))
        self.review["global_constraints"].append("INCOMPLETE_EVIDENCE")
        self.assertIsNone(self.compare()["comparison"])

    def test_no_substitution_for_missing_evidence(self):
        self.review["held_issue_comparisons"][0]["duration_days"] = "241"
        pair = self.compare()["comparison"]
        self.assertIsNone(pair["lower_stress"])
        self.assertIsNone(pair["premium_vs_lower_stress_rub"])
        self.terms[A]["coupon"] = NOW.date() + timedelta(days=7)
        self.terms[B]["yield_basis"] = "дата неизвестна"
        self.assertEqual(self.compare()["status"], "unavailable")

    def test_closed_stale_mismatched_and_sell_only_cannot_enter(self):
        for bad in (
            {"status": "unavailable"},
            {"face_rub": "501"},
            {"max_buy_lots": None},
            {"bid_lots": 0},
            {"lot_units": 3},
            {"ask_lot_rub": "1020"},
            {"received_at": (NOW - timedelta(seconds=61)).isoformat()},
            {"observed_at": (NOW - timedelta(days=1)).isoformat()},
        ):
            with self.subTest(bad):
                self.quotes[A] = quote(**bad)
                self.assertEqual(self.compare()["comparison"]["yield_leader"]["isin"], B)

    def test_open_trial_is_frozen_and_exit_uses_observed_bid_not_forecast(self):
        saved = self.opened()
        tomorrow = NOW + timedelta(days=1)
        interim = {A: quote(tomorrow, bid_lot_rub="970"), B: quote(tomorrow)}
        ongoing, outcome = advance(saved, self.compare(), interim, tomorrow, 60)
        self.assertIsNone(outcome)
        self.assertEqual(saved["trial"]["entry_id"], ongoing["entry_id"])
        self.assertEqual(saved["trial"]["marks"], {})
        final = NOW + timedelta(days=7)
        exits = {
            A: quote(final, bid_lot_rub="1010", ask_lot_rub="1011", accrued_rub="10"),
            B: quote(final, bid_lot_rub="1005", ask_lot_rub="1006", accrued_rub="8"),
        }
        trial, outcome = advance(
            {**saved, "trial": ongoing}, {"status": "unavailable"}, exits, final, 60
        )
        self.assertIsNone(trial)
        self.assertEqual(outcome["status"], "complete")
        self.assertEqual(outcome["vs_cash_rub"], Decimal("23.970"))
        self.assertEqual(outcome["vs_lower_stress_rub"], Decimal("14.985"))
        self.assertGreater(outcome["marks"][A]["observed_drawdown_fraction"], Decimal(".02"))

    def test_incomplete_or_late_exit_has_no_fictional_pnl(self):
        saved = self.opened()
        for change in (
            {"bid_lots": 2},
            {"accrued_rub": "0"},
            {"face_rub": "450"},
            {"board": "OTHER"},
            {"received_at": NOW.isoformat()},
        ):
            due = NOW + timedelta(days=7)
            quotes = {A: quote(due, **change), B: quote(due)}
            _, outcome = advance(saved, {"status": "unavailable"}, quotes, due, 60)
            self.assertEqual(outcome["status"], "unknown")
            self.assertNotIn("vs_cash_rub", outcome)
        _, outcome = advance(saved, {"status": "conditional"}, {}, due + timedelta(days=1), 60)
        self.assertEqual(outcome["reason"], "missed_horizon")

    def test_daily_output_cannot_change_primary_decision_or_allocate_on_empty_data(self):
        review = {
            "new_issue_comparisons": [],
            "held_issue_comparisons": [],
            "global_constraints": [],
        }
        source = {
            "portfolio_as_of": NOW.isoformat(),
            "account_ref": "fake",
            "opportunity_review": review,
            "primary_action": "HOLD",
        }
        before = deepcopy(source)
        with (
            tempfile.TemporaryDirectory() as tmp,
            patch("invest_agent.paper_quotes.exit_quotes") as exits,
        ):
            result = daily_paper(
                source,
                SimpleNamespace(new_bond_candidates=[]),
                SimpleNamespace(positions=[]),
                [],
                None,
                None,
                CAPITAL,
                Path(tmp),
                60,
            )
            exits.assert_not_called()
        self.assertEqual(source, before)
        self.assertEqual(result["mode"], "research_only")
        self.assertIsNone(result["trial"])
        self.assertEqual(result["screen"]["status"], "unavailable")
        json.dumps(result)
