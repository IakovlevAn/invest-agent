import unittest
from dataclasses import replace
from datetime import timedelta
from decimal import Decimal
from types import SimpleNamespace

from test_bond_report import bond, discount_bond
from test_trade_proposal import NOW, POLICY_PATH, basket_report_and_snapshot, new_candidate

from invest_agent.bond_report import market_yield
from invest_agent.domain import Side
from invest_agent.manager import ManagerAction, ManagerPolicy
from invest_agent.opportunities import review_opportunities, rotation_research


class OpportunityTests(unittest.TestCase):
    def setUp(self):
        self.policy, base, _ = basket_report_and_snapshot()
        self.limits = ManagerPolicy.from_toml(POLICY_PATH)
        self.candidate = new_candidate(amount="0")
        self.report = replace(base, new_bond_candidates=(self.candidate,), data_failures=())
        self.q = SimpleNamespace(
            isin=self.candidate.isin,
            side=Side.BUY,
            lot_size=2,
            face_value=Decimal(1000),
            accrued_interest=Decimal(10),
            offer=Decimal(99),
            bid=Decimal(98),
            trading_is_open=True,
            blockers=(),
            broker_catalog_available=True,
            class_code="TQCB",
            quote_observed_at=NOW.isoformat(),
            quote_received_at=None,
        )

    def row(self, cash=Decimal(3000)):
        result = review_opportunities(
            self.report,
            [self.q],
            {} if cash is None else {"T1": cash},
            self.policy,
            self.limits,
            now=NOW,
            max_age=60,
        )
        return result["new_issue_comparisons"][0]

    def test_round_trip_dirty_cost_and_delta_under_global_pause(self):
        first, second = self.report.decisions
        self.report = replace(
            self.report,
            decisions=(
                replace(first, action=ManagerAction.URGENT_REVIEW),
                second,
            ),
        )
        row = self.row()
        self.assertIn("PORTFOLIO_REVIEW", row["constraints"])
        self.assertEqual(Decimal(row["dirty_lot_rub"]), 2000)
        self.assertEqual(Decimal(row["round_trip_spread_rub"]), 20)
        self.assertEqual(Decimal(row["added_credit_stress_rub"]), 40)
        self.assertEqual(
            Decimal(row["credit_stress_after_rub"]), self.report.credit_stress_loss_rub + 40
        )
        self.assertEqual(Decimal(row["issuer_bond_share_after"]), Decimal(2000) / 102000)
        self.assertEqual(self.report.new_bond_candidates[0].recommended_add_rub, 0)
        self.assertTrue(row["standalone_capacity"]["conditional_on_review"])
        self.assertEqual(row["standalone_capacity"]["max_units"], 2)

    def test_size_respects_multiple_lots_and_issuer_limit(self):
        row = self.row(Decimal(50000))
        plan = row["standalone_capacity"]
        self.assertEqual(plan["max_units"], 16)
        self.assertLessEqual(Decimal(plan["issuer_share_after"]), Decimal("0.15"))
        self.assertGreater(Decimal(18000) / 118000, Decimal("0.15"))
        self.assertNotIn("standalone_capacity", self.row(Decimal(2000)))

    def test_held_issue_is_compared_separately(self):
        first, second = self.report.decisions
        self.report = replace(
            self.report,
            decisions=(
                replace(first, action=ManagerAction.ADD_CANDIDATE),
                second,
            ),
        )
        self.q.isin = first.isin
        result = review_opportunities(
            self.report,
            [self.q],
            {"T1": Decimal(3000)},
            self.policy,
            self.limits,
            now=NOW,
            max_age=60,
        )
        self.assertEqual(result["held_issue_comparisons"][0]["isin"], first.isin)
        self.assertEqual(result["held_issue_comparisons"][0]["standalone_capacity"]["max_units"], 2)
        self.assertNotIn("standalone_capacity", result["new_issue_comparisons"][0])

    def test_cash_missing_bid_and_old_quote(self):
        self.assertIn("MISSING_SETTLEMENT_CASH", self.row(None)["constraints"])
        self.assertIn("INSUFFICIENT_CASH", self.row(Decimal(1900))["constraints"])
        self.q.bid = None
        self.assertNotIn("round_trip_spread_rub", self.row())
        self.q.quote_observed_at = (NOW - timedelta(seconds=61)).isoformat()
        self.assertNotIn("dirty_lot_rub", self.row())
        self.q.quote_received_at = NOW.isoformat()
        self.assertIn("dirty_lot_rub", self.row())
        self.q.quote_observed_at = (NOW - timedelta(days=1)).isoformat()
        self.assertNotIn("dirty_lot_rub", self.row())
        self.q.trading_is_open = False
        self.assertIn("SESSION_OR_INSTRUMENT_UNAVAILABLE", self.row()["constraints"])

    def test_sibling_issue_and_missing_risk(self):
        self.report = replace(
            self.report,
            new_bond_candidates=(
                replace(self.candidate, emitter_id=self.report.decisions[1].emitter_id),
            ),
        )
        self.assertIn("ISSUER_LIMIT", self.row()["constraints"])
        self.report = replace(self.report, decisions=self.report.decisions[:1])
        self.assertNotIn("credit_stress_after_rub", self.row())

    def test_rotation_pairs_need_comparable_risk_and_duration_even_without_cash(self):
        first = replace(
            self.report.decisions[0],
            duration_days=Decimal(500),
            comparable_yield_percent=Decimal(18),
            contextual_review={"mode": "NORMAL"},
        )
        report = replace(self.report, decisions=(first,), cash_rub=Decimal(0))
        (pair,) = rotation_research(report, set())
        self.assertEqual(Decimal(pair["yield_gap_pp"]), 2)
        self.assertEqual(rotation_research(report, {self.candidate.emitter_id}), [])
        protected = replace(report, decisions=(replace(first, isin="RU000A000099"),))
        self.assertEqual(rotation_research(protected, set()), [])
        for change in (
            {"duration_days": Decimal(601)},
            {"emitter_id": first.emitter_id},
            {"bcs_availability_verified": False},
            {"stress_loss_fraction": Decimal(".15")},
            {"comparable_yield_percent": Decimal(18)},
        ):
            alt = replace(self.candidate, **change)
            changed = replace(report, new_bond_candidates=(alt,))
            self.assertEqual(rotation_research(changed, set()), [])

    def early(self, ctx, **overrides):
        first = replace(
            self.report.decisions[0],
            duration_days=Decimal(500),
            comparable_yield_percent=Decimal(18),
            stress_loss_fraction=Decimal(".07"),
            contextual_review=ctx,
        )
        first = replace(first, **overrides)
        report = replace(self.report, decisions=(first, self.report.decisions[1]))
        result = review_opportunities(
            report,
            [self.q],
            {"T1": Decimal(3000)},
            self.policy,
            self.limits,
            now=NOW,
            max_age=60,
        )
        self.assertEqual(
            report.decisions[0].recommended_reduce_units,
            overrides.get("recommended_reduce_units", 0),
        )
        return result["early_reduction_review"]

    def test_early_review_without_price_breach_or_order(self):
        (row,) = self.early({"mode": "NORMAL"})
        self.assertEqual(Decimal(row["indicative_holding_premium_pp_annual"]), -2)
        self.assertEqual(Decimal(row["additional_stress_pp"]), 5)
        self.assertNotIn("recommended_reduce_units", row)
        self.assertIsNone(row["exit_quote"])
        self.assertEqual(self.early({"mode": "NORMAL"}, comparable_yield_percent=Decimal(22)), [])
        self.assertEqual(self.early({"mode": "NORMAL"}, emitter_id=self.candidate.emitter_id), [])
        self.assertEqual(self.early({"mode": "NORMAL"}, duration_days=Decimal(200)), [])

    def test_credit_thesis_review_does_not_require_a_replacement_or_clear_a_hold(self):
        self.report = replace(self.report, new_bond_candidates=())
        ctx = {"mode": "CREDIT_DETERIORATION", "rating_signals": ["RATING_WATCH"]}
        (row,) = self.early(ctx, credit_warning=True, comparable_yield_percent=None)
        self.assertIsNone(row["indicative_holding_premium_pp_annual"])
        self.assertIn("RATING_WATCH", row["triggers"])
        for mode in ("OWNER_EXIT_PENDING", "OWNER_HOLD_EXCEPTION", "EVIDENCE_CONFLICT"):
            self.assertEqual(self.early(dict(ctx, mode=mode)), [])
        self.assertEqual(self.early(ctx, isin="RU000A000099"), [])
        self.assertEqual(self.early(ctx, recommended_reduce_units=3), [])
        self.assertEqual(self.early(dict(ctx, plan_completed=True)), [])
        self.assertEqual(self.early(dict(ctx, position_plan={"target_quantity": 10})), [])

    def test_early_review_preserves_dated_trigger_and_ignores_historical_events(self):
        self.report = replace(self.report, new_bond_candidates=())
        for code in ("RATING_DOWNGRADE", "RATING_WITHDRAWN"):
            with self.subTest(code=code):
                event = {"code": code, "agency": "A", "recent_30d": False}
                ctx = {
                    "mode": "ISSUER_REVIEW",
                    "rating_signals": [code],
                    "rating_events": [event],
                }
                self.assertEqual(self.early(ctx), [])
                recent = dict(event, recent_30d=True)
                (row,) = self.early(dict(ctx, rating_events=[event, recent]))
                self.assertEqual(row["triggers"], [code])
                self.assertEqual(row["rating_events"], [recent])

    def test_preliminary_exit_never_assumes_an_old_or_closed_quote(self):
        level = dict(
            price_basis="BCS_FRESH_BID",
            trading_is_open=True,
            dirty_bid_rub_per_unit="998",
            bid_observed_at=NOW.isoformat(),
            quote_received_at=NOW.isoformat(),
        )
        ctx = {"mode": "NORMAL", "protective_level": level}
        self.assertEqual(self.early(ctx)[0]["exit_quote"]["dirty_bid_rub_per_unit"], "998")
        for change in (
            {"trading_is_open": False},
            {"price_basis": "LAST_COMPLETED_SESSION_CLOSE"},
            {"quote_received_at": (NOW - timedelta(seconds=61)).isoformat()},
            {"bid_observed_at": (NOW - timedelta(days=1)).isoformat()},
        ):
            stale = dict(ctx, protective_level={**level, **change})
            self.assertIsNone(self.early(stale)[0]["exit_quote"])

    def test_basis_and_discount_recalculation(self):
        b = bond("TEST", 1)
        self.assertIn("к погашению", market_yield(b)[1])
        floating = replace(b, facts=replace(b.facts, bond_type="Флоатер"))
        self.assertIsNone(market_yield(floating)[0])
        discount = discount_bond()
        self.assertNotEqual(market_yield(discount)[0], discount.market.effective_yield_percent)
        self.assertIn("ACT/365", market_yield(discount)[1])
