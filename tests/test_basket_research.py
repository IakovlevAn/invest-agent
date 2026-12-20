"""End-to-end tests use synthetic prices and saved schedules, never a live account."""

import json
import tempfile
import unittest
from copy import deepcopy
from dataclasses import asdict, replace
from datetime import datetime, timedelta
from decimal import Decimal as D
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from test_forward_pricing import FIRST, LAST, SCHEDULE, TODAY

from invest_agent.basket_research import _grid, collect_research, compare_baskets
from invest_agent.paper import daily_paper

NOW = SCHEDULE.fetched_at + timedelta(seconds=30)
A, B, C = ("RU000A000001", "RU000A000002", "RU000A000003")
CURVE = {
    "date": TODAY.isoformat(),
    "source_url": "https://example.test/curve",
    "rates": {"0.25": "13", "1": "14", "2": "14.5", "3": "15"},
}


def note(scope="isin", target=A, impact="negative", status="verified"):
    return dict(
        scope=scope,
        target=target,
        impact=impact,
        status=status,
        summary="event",
        event_date=TODAY.isoformat(),
        checked_on=TODAY.isoformat(),
        valid_until=TODAY.isoformat(),
        source_url="https://example.test/press",
    )


def setup():
    source = {
        "portfolio_as_of": NOW.isoformat(),
        "portfolio": {
            "managed_value_rub": "105000",
            "cash_rub": "5000",
            "bond_value_rub": "100000",
            "credit_stress_loss_rub": "4000",
        },
        "decisions": [
            dict(
                isin="RU000A000009",
                emitter_id=9,
                broad_rating_band="HIGH",
                market_value_rub="100000",
                duration_days="375",
                comparable_yield_percent="18",
                stress_loss_fraction="0.04",
                action="HOLD",
            )
        ],
        "new_bond_candidates": [],
        "opportunity_review": {
            "new_issue_comparisons": [],
            "held_issue_comparisons": [],
            "global_constraints": [],
        },
        "rate_model": {
            "source": {"effective_date": TODAY.isoformat()},
            "current_key_rate_percent": "14",
        },
        "public_signals": {
            "checks": [{"channel": c, "status": "OK"} for c in ("marythebond", "corpbonds")]
        },
        "data_failures": [],
    }
    quotes, calendars = {}, {}
    for issuer, (isin, price) in enumerate(((A, 870), (B, 880), (C, 900)), 1):
        book = {
            "status": "ok",
            "ticker": isin,
            "received_at": NOW.isoformat(),
            "observed_at": NOW.isoformat(),
            "quote_received_at": NOW.isoformat(),
            "board": "TQCB",
            "face_rub": "1000",
            "accrued_rub": "0",
            "lot_units": 1,
            "bid_lot_rub": price - 1,
            "ask_lot_rub": price,
            "max_buy_lots": 5,
            "ask_lots": 10,
            "bid_lots": 10,
        }
        quotes[isin] = book
        calendars[isin] = json.loads(
            json.dumps(asdict(replace(SCHEDULE, secid=isin, isin=isin)), default=str)
        )
        source["new_bond_candidates"].append(
            dict(
                isin=isin,
                emitter_id=issuer,
                broad_rating_band="HIGH",
                stress_loss_fraction="0.04",
                bcs_availability_verified=True,
            )
        )
        source["opportunity_review"]["new_issue_comparisons"].append(
            dict(
                isin=isin,
                name=isin,
                origin="NEW",
                duration_days=500,
                settlement="T1",
                units=1,
                dirty_lot_rub=price,
                ask_percent_of_face=D(price) / 10,
                round_trip_spread_rub=1,
                added_credit_stress_rub=D(price) * D(".04"),
                constraints=[],
                standalone_capacity=dict(max_units=5, conditional_on_review=False),
            )
        )
    return source, quotes, calendars


class ResearchTests(unittest.TestCase):
    def setUp(self):
        self.source, self.quotes, self.calendars = setup()
        self.context = {"groups": {str(x): "issuer" + str(x) for x in (1, 2, 3, 9)}}
        self.rows = self.source["opportunity_review"]["new_issue_comparisons"]

    def calculate(self, capital=D(5000), **kwargs):
        return compare_baskets(
            self.source,
            self.quotes,
            self.calendars,
            kwargs.pop("curve", CURVE),
            now=NOW,
            capital=capital,
            context=self.context,
            **kwargs,
        )

    def test_frontier_has_cash_constraint_order_and_no_implicit_authority(self):
        self.context["observations"] = [note("macro", "market", impact="neutral")]
        raw = deepcopy(self.source)
        result = self.calculate()
        self.assertEqual(self.source, raw)
        self.assertFalse(result["orders_created"])
        self.assertEqual(result["mode"], "research_only")
        self.assertEqual(result["status"], "conditional")
        self.assertIn("FUNDING_CHECK_REQUIRED", result["blockers"])
        self.assertIn("EXPOSURES_INCOMPLETE", result["blockers"])
        self.assertIsNone(result["portfolio_return_forecast"])
        self.assertEqual(result["combinations"], 6**3 - 1)
        self.assertEqual(result["baseline"]["one_year_ofz_proxy_rub"], 700)
        v = result["variants"]

        def pick(name):
            return v[v[name].get("same_as", name)]

        d, b, h = (pick(n) for n in ("defensive", "balanced", "higher_return"))
        self.assertLessEqual(d["extra_loss_rub"], b["extra_loss_rub"])
        self.assertLessEqual(b["extra_loss_rub"], h["extra_loss_rub"])
        self.assertGreaterEqual(b["excess_rub"], h["excess_rub"] * D(".75"))
        self.assertEqual(h["lots"], {A: 5})
        self.assertGreater(b["pnl_rub"]["base"], b["pnl_rub"]["combined_illiquid"])
        for basket in d, b, h:
            self.assertLessEqual(basket["cash_used_rub"], 5000)
            self.assertGreater(basket["excess_rub"], 0)
            self.assertLessEqual(basket["joint_stress_percent"], 15)
            self.assertEqual(basket["principal_rub"], 400 * sum(basket["lots"].values()))
        self.rows.reverse()
        self.assertEqual(self.calculate()["variants"], v)

    def test_known_group_and_bid_capacity(self):
        self.context["groups"]["1"] = "issuer9"
        self.quotes[B]["bid_lots"] = 1
        result = self.calculate()
        self.assertEqual(next(x for x in result["priced"] if x["isin"] == B)["max_lots"], 1)
        for basket in result["variants"].values():
            self.assertNotIn(A, basket.get("lots", {}))
            self.assertLessEqual(basket.get("lots", {}).get(B, 0), 1)

    def test_candidate_downgrade_and_uncertain_redemption(self):
        self.source["new_bond_candidates"][0]["rating_events"] = [
            {
                "scope": "ISSUE",
                "isin": A,
                "code": "RATING_DOWNGRADE",
                "release_date": TODAY.isoformat(),
                "release_url": "https://example.test/credit",
            }
        ]
        self.calendars[B]["coupons"][0]["coupon_date"] = (TODAY + timedelta(days=1)).isoformat()
        self.quotes[C]["quote_observed_at"] = (NOW - timedelta(days=1)).isoformat()
        result = self.calculate()
        self.assertEqual(
            result["excluded"],
            {A: "adverse_event", B: "settlement_boundary", C: "stale_quote_event"},
        )
        self.assertFalse(result["variants"])

    def test_no_selection_below_government_curve(self):
        poor = {**CURVE, "rates": {"0.25": "35", "1": "35", "2": "35", "3": "35"}}
        result = self.calculate(curve=poor)
        self.assertEqual(result["status"], "no_selection")
        self.assertTrue(all(v == "no_sovereign_premium" for v in result["excluded"].values()))

    def test_verified_event_and_rumour_never_add_risk(self):
        self.context["observations"] = [
            note(),
            note(target=B, status="unverified"),
            note(impact="positive"),
        ]
        result = self.calculate()
        self.assertEqual(result["excluded"][A], "adverse_event")
        self.assertEqual(result["excluded"][B], "needs_verification")
        self.assertEqual([x["isin"] for x in result["priced"]], [C])

    def test_news_moves_shock_not_base_or_probability(self):
        before = self.calculate()
        self.context["observations"] = [note("macro", "market")]
        after = self.calculate()
        self.assertEqual(after["macro"]["yield_shifts_pp"]["combined"], 6)
        self.assertEqual(
            after["priced"][0]["pnl_rub"]["base"], before["priced"][0]["pnl_rub"]["base"]
        )
        self.assertLess(
            after["priced"][0]["pnl_rub"]["combined"], before["priced"][0]["pnl_rub"]["combined"]
        )

    def test_incomplete_execution_evidence_and_pauses(self):
        self.source["opportunity_review"]["global_constraints"] = ["PORTFOLIO_REVIEW"]
        for row in self.rows:
            row["constraints"] = ["PORTFOLIO_REVIEW"]
            row["standalone_capacity"]["conditional_on_review"] = True
        self.assertEqual(self.calculate()["status"], "conditional")
        self.rows[0]["constraints"] = []
        self.source["new_bond_candidates"][1]["bcs_availability_verified"] = False
        self.quotes[C]["received_at"] = (NOW - timedelta(seconds=61)).isoformat()
        result = self.calculate()
        self.assertEqual(result["variants"], {})
        self.assertEqual(set(result["excluded"]), {A, B, C})
        self.source["data_failures"] = ["placeholder"]
        self.assertEqual(self.calculate()["status"], "unavailable")

    def test_no_unknown_exposure_or_lookahead(self):
        self.assertIn("MACRO_BRIEF_MISSING", self.calculate()["blockers"])
        with self.assertRaises(ValueError):
            self.calculate(curve={**CURVE, "date": (TODAY + timedelta(days=1)).isoformat()})
        self.source["portfolio"]["managed_value_rub"] = "120000"
        with self.assertRaises(ValueError):
            self.calculate()
        self.source["portfolio"]["managed_value_rub"] = "105000"
        self.source["decisions"].append(self.source["decisions"][0])
        with self.assertRaises(ValueError):
            self.calculate()

    def test_single_lot_does_not_generate_three_identical_recommendations(self):
        result = self.calculate(D(880))
        pick = result["variants"]["defensive"]
        self.assertAlmostEqual(
            pick["recovery_diagnostic"]["basket_pnl_rub"], D(400) - pick["cash_used_rub"]
        )
        self.assertEqual(result["frontier_size"], 1)
        self.assertEqual(result["variants"]["balanced"], {"same_as": "defensive"})
        self.assertEqual(self.calculate(D(100))["variants"], {})
        self.assertEqual(self.calculate(D(0))["status"], "unavailable")

    def test_joint_shock_can_exceed_budget_with_credit_alone_inside_limit(self):
        self.source["portfolio"].update(
            managed_value_rub="200000", cash_rub="5000", credit_stress_loss_rub="10900"
        )
        self.source["decisions"][0]["stress_loss_fraction"] = "0.109"
        self.source["asset_dynamics"] = {
            "assets": [
                {"ticker": "TEST", "instrument_type": "STOCK", "market_value_rub": 95000},
                {"instrument_type": "STOCK", "market_value_rub": 500000, "tradable": False},
            ]
        }
        result = self.calculate()
        self.assertEqual(result["baseline"]["credit_plus_equity_shock_rub"], 29900)
        self.assertEqual(result["variants"], {})

    def test_big_grids_are_explicit_and_bounded(self):
        legs = [dict(max_lots=10000) for _ in range(10)]
        self.assertTrue(_grid(legs, 3, 150000))
        self.assertTrue(
            all(
                1 in leg["sizes"] and 10000 in leg["sizes"] and len(leg["sizes"]) <= 9
                for leg in legs
            )
        )

    def test_live_adapter_rejects_mismatched_offer_and_maturity(self):
        terms = {
            i: dict(face=D(1000), maturity=LAST, coupon=FIRST, offer=None) for i in self.quotes
        }
        terms[A]["offer"] = FIRST
        terms[B]["maturity"] = FIRST
        with (
            tempfile.TemporaryDirectory() as tmp,
            patch("invest_agent.curve.fetch_curve", return_value=CURVE),
            patch(
                "invest_agent.market.moex.MoexIssClient.fetch_bond_schedule",
                side_effect=lambda i: replace(SCHEDULE, secid=i, isin=i),
            ),
            patch("invest_agent.basket_research.datetime", wraps=datetime) as clock,
        ):
            clock.now.return_value = NOW
            result = collect_research(
                self.source, self.quotes, D(5000), Path(tmp) / "history", terms=terms
            )
        self.assertEqual([x["isin"] for x in result["priced"]], [C])
        self.assertEqual(result["status"], "conditional")
        json.dumps(result)

    def test_daily_output_and_curve_failure_are_isolated_from_recommendation(self):
        self.source.update(account_ref="test", primary_action="HOLD")
        original = deepcopy(self.source)
        terms = dict(
            maturity=LAST,
            coupon=FIRST,
            offer=None,
            face=D(1000),
            yield_basis="к погашению",
            security_source="https://example.test/",
        )
        report = SimpleNamespace(
            new_bond_candidates=[
                SimpleNamespace(isin=isin, observation=object()) for isin in self.quotes
            ]
        )
        with (
            tempfile.TemporaryDirectory() as tmp,
            patch("invest_agent.paper_quotes.enrich_quotes", return_value=self.quotes),
            patch("invest_agent.paper.terms_for", return_value=terms),
            patch("invest_agent.curve.fetch_curve", side_effect=[CURVE, ValueError("test")]),
            patch(
                "invest_agent.market.moex.MoexIssClient.fetch_bond_schedule",
                side_effect=lambda i: replace(SCHEDULE, secid=i, isin=i),
            ),
            patch("invest_agent.basket_research.datetime", wraps=datetime) as clock,
            patch("invest_agent.paper.datetime", wraps=datetime) as paper_clock,
        ):
            clock.now.return_value = paper_clock.now.return_value = NOW
            results = [
                daily_paper(
                    self.source,
                    report,
                    SimpleNamespace(positions=[]),
                    [],
                    None,
                    None,
                    D(5000),
                    Path(tmp) / "history",
                    60,
                )
                for _ in range(2)
            ]
        self.assertTrue(results[0]["baskets"]["variants"])
        self.assertFalse(results[0]["baskets"]["orders_created"])
        self.assertEqual(results[1]["baskets"]["status"], "unavailable")
        self.assertEqual(results[0]["trial"], results[1]["trial"])
        self.assertEqual(original, self.source)
