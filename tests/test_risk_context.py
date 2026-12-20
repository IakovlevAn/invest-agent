from __future__ import annotations

import json
import tempfile
import unittest
from dataclasses import replace
from datetime import timedelta
from decimal import Decimal
from pathlib import Path
from unittest.mock import patch

from test_credit import FakeRatingsClient, action
from test_manager import NOW, POLICY_PATH, bond, inputs, manager_policy, rating
from test_moex import FakeTransport, response

from invest_agent.asset_dynamics import (
    AssetHistoricalValue,
    AssetPriceDynamics,
    PortfolioAssetDynamicsReport,
    PriceWindowChange,
)
from invest_agent.cli import _apply_bcs_manager_constraints
from invest_agent.credit import CreditAnalysisPolicy, CreditPortfolioAnalyzer, RatingBand
from invest_agent.domain import InstrumentType
from invest_agent.manager import ManagerAction, PortfolioManager
from invest_agent.market.moex import MoexIssClient, MoexPriceHistory, MoexPricePoint
from invest_agent.policy import InvestmentPolicy
from invest_agent.risk_context import (
    RiskReviewPolicy,
    analyze_context,
    load_review_evidence,
)


class ContextTests(unittest.TestCase):
    def case(
        self,
        end="80",
        corporate="99",
        government="99",
        ratings_client=None,
        faces=None,
        thin=False,
        evidence=None,
        last_age=1,
        benchmark_gap=False,
    ):
        records = (
            bond("RISK", emitter_id=1, value="30000", yield_percent="42"),
            bond("OTHER", emitter_id=2, value="270000", yield_percent="18"),
        )
        m = records[0].moex.market
        records = (
            replace(
                records[0],
                moex=replace(
                    records[0].moex,
                    market=replace(
                        m,
                        bid_percent=Decimal(end),
                        offer_percent=Decimal(end) + (10 if thin else Decimal("0.1")),
                    ),
                ),
            ),
            records[1],
        )
        audit, bonds, credit = inputs(
            records,
            (
                rating("RISK", emitter_id=1, band=RatingBand.STRONG),
                rating("OTHER", emitter_id=2, band=RatingBand.HIGHEST),
            ),
            cash="10000",
        )
        if ratings_client:
            credit = CreditPortfolioAnalyzer(
                ratings_client, CreditAnalysisPolicy(400), now=lambda: NOW
            ).analyze(bonds)
        points = tuple(
            MoexPricePoint(
                NOW.date() - timedelta(days=days),
                Decimal(price),
                100,
                Decimal("1000000"),
                Decimal(face),
                Decimal(accint),
            )
            for days, price, face, accint in (
                (31, "100", "1000", "10"),
                (7, "100", "1000", "11"),
                (last_age + 2, str(Decimal(end) + 2), "1000", "12"),
                (last_age + 1, str(Decimal(end) + 1), "1000", "0"),
                (last_age, end, "670" if faces else "1000", "1"),
            )
        )
        asset = AssetPriceDynamics(
            "RISK",
            "test",
            InstrumentType.BOND,
            "TQCB",
            Decimal("10"),
            Decimal("30000"),
            Decimal(end),
            "PERCENT_OF_FACE",
            (
                PriceWindowChange(
                    7, str(NOW.date() - timedelta(days=7)), Decimal("100"), Decimal(end) - 100
                ),
            ),
            "SEVERE",
            "https://iss.moex.test/RISK",
            None,
            tuple(AssetHistoricalValue(p, None, None) for p in points),
            NOW.isoformat(),
        )
        dynamics = PortfolioAssetDynamicsReport(NOW.isoformat(), NOW.isoformat(), (asset,), ())
        histories = {}
        for code, close in (("RGBI", government), ("RUCBCPNS", corporate)):
            if benchmark_gap and code == "RUCBCPNS":
                continue
            histories[code] = MoexPriceHistory(
                code,
                "SNDX" if code == "RGBI" else "RTSI",
                "index",
                tuple(
                    MoexPricePoint(
                        p.trade_date,
                        Decimal("100") if i < 2 else Decimal(close),
                        None,
                        None,
                        yield_percent=Decimal("15"),
                        duration_days=Decimal("1000"),
                    )
                    for i, p in enumerate(points)
                ),
                f"https://iss.moex.test/{code}",
                NOW,
            )
        context = analyze_context(bonds, credit, dynamics, histories, RiskReviewPolicy(), evidence)
        manager = PortfolioManager(
            InvestmentPolicy.from_toml(POLICY_PATH), manager_policy(), now=lambda: NOW
        )
        base = manager.recommend(audit, bonds, credit)
        report = manager.apply_contextual_risk(base, audit, bonds, context)
        decision = next(x for x in report.decisions if x.ticker == "RISK")
        return manager, audit, bonds, credit, dynamics, histories, context, report, decision

    def test_marketwide_drop_never_halves_a_bond(self):
        *_, decision = self.case(end="70", corporate="70", government="70")
        self.assertEqual(decision.contextual_review["mode"], "MARKET_REVIEW")
        self.assertEqual(decision.recommended_reduce_units, 0)
        self.assertEqual(decision.action, ManagerAction.DO_NOT_ADD)

    def test_dislocation_is_diagnostic_and_cannot_invent_sale_size(self):
        *_, report, decision = self.case()
        self.assertEqual(decision.contextual_review["mode"], "PERSISTENT_DISLOCATION")
        self.assertEqual(decision.stress_loss_fraction, Decimal("0.07"))
        self.assertEqual(decision.recommended_reduce_units, 0)
        self.assertEqual(decision.action, ManagerAction.URGENT_REVIEW)
        self.assertEqual(
            Decimal(decision.contextual_review["diagnostic_stress_loss_rub"]), Decimal("10500")
        )
        self.assertEqual(report.scenarios[1].estimated_sale_proceeds_rub, 0)
        self.assertEqual(report.scenarios[1].invested_cash_rub, 0)

    def test_reapplying_context_does_not_repeat_fractional_sale(self):
        manager, audit, bonds, _, _, _, context, report, decision = self.case()
        again = manager.apply_contextual_risk(report, audit, bonds, context)
        actual = next(x for x in again.decisions if x.isin == decision.isin)
        self.assertEqual(actual.recommended_reduce_units, decision.recommended_reduce_units)

    def test_credit_event_matters_even_during_marketwide_selloff(self):
        downgrade = action(
            inn="0000000001",
            value="A+(RU)",
            released=NOW.date(),
            rating_action="Кредитный рейтинг понижен",
        )
        *_, decision = self.case(
            end="70",
            corporate="70",
            government="70",
            ratings_client=FakeRatingsClient(issuer=(downgrade,)),
        )
        self.assertEqual(decision.contextual_review["mode"], "CREDIT_DETERIORATION")
        self.assertEqual(decision.stress_loss_fraction, Decimal("0.07"))
        self.assertEqual(decision.recommended_reduce_units, 0)
        self.assertEqual(decision.action, ManagerAction.URGENT_REVIEW)

    def test_outlooks_need_review_but_do_not_confirm_credit_deterioration(self):
        historical = action(
            inn="0000000001",
            agency="A",
            released=NOW.date() - timedelta(days=170),
            rating_action="Рейтинг отозван",
        )
        for outlook in ("Развивающийся", "Негативный", "Под наблюдением", "Uncertain"):
            with self.subTest(outlook=outlook):
                current = action(
                    inn="0000000001",
                    agency="B",
                    released=NOW.date(),
                    outlook=outlook,
                )
                *_, decision = self.case(
                    end="100",
                    ratings_client=FakeRatingsClient(issuer=(current, historical)),
                )
                ctx = decision.contextual_review
                self.assertEqual(ctx["mode"], "ISSUER_REVIEW")
                self.assertIsNone(ctx["stress_floor"])
                self.assertEqual(ctx["rating_signals"], ["RATING_WATCH"])
                self.assertEqual(ctx["rating_events"][0]["outlook"], outlook)
                self.assertEqual(decision.action, ManagerAction.URGENT_REVIEW)
                self.assertEqual(decision.recommended_add_rub, 0)
                self.assertEqual(decision.recommended_reduce_units, 0)

    def test_other_agency_cannot_refresh_an_older_downgrade(self):
        stable = action(inn="0000000001", agency="B", released=NOW.date())
        for age, expected in ((30, "CREDIT_DETERIORATION"), (31, "ISSUER_REVIEW")):
            with self.subTest(age=age):
                previous = action(
                    inn="0000000001",
                    agency="A",
                    object_id="first",
                    rating_action="Понижение кредитного рейтинга",
                    released=NOW.date() - timedelta(days=age),
                )
                *_, decision = self.case(
                    end="100",
                    ratings_client=FakeRatingsClient(issuer=(previous, stable)),
                )
                ctx = decision.contextual_review
                self.assertEqual(ctx["mode"], expected)
                (event,) = ctx["rating_events"]
                self.assertEqual(event["agency"], "A")
                self.assertEqual(event["scope"], "ISSUER")
                self.assertEqual(event["object_id"], "first")
                self.assertEqual(event["release_date"], previous.release_date.isoformat())
                self.assertEqual(event["recent_30d"], age == 30)

    def test_stable_rating_does_not_reopen_reviewed_plan_due_to_other_agency(self):
        stable = action(inn="0000000001", agency="B", released=NOW.date())
        old_watch = action(
            inn="0000000001",
            agency="A",
            outlook="Развивающийся",
            released=NOW.date() - timedelta(days=70),
        )
        plan = dict(
            self.plan(target="10", basis="HOLD_REVIEW"),
            reviewed_at=(NOW - timedelta(days=1)).isoformat(),
        )
        *_, decision = self.case(
            end="100",
            ratings_client=FakeRatingsClient(issuer=(old_watch, stable)),
            evidence={"position_plans": [plan]},
        )
        self.assertEqual(decision.contextual_review["mode"], "ANALYST_PLAN")
        self.assertEqual(decision.recommended_reduce_units, 0)
        self.assertEqual(decision.recommended_add_rub, 0)

    def test_new_exact_issue_event_reopens_plan_without_sizing_a_sale(self):
        stable = action(inn="0000000001", released=NOW.date())
        for change in (
            {"rating_action": "Рейтинг отозван"},
            {"rating_action": "Рейтинг понижен"},
            {"outlook": "Под наблюдением"},
        ):
            for days_ago in (0, 1):
                with self.subTest(change=change, days_ago=days_ago):
                    plan = dict(
                        self.plan(),
                        reviewed_at=(NOW - timedelta(days=days_ago)).isoformat(),
                    )
                    issue = action(
                        inn="0000000001",
                        isin="RISK",
                        object_id="exact",
                        released=NOW.date(),
                        **change,
                    )
                    client = FakeRatingsClient(issuer=(stable,), issues={"RISK": (issue,)})
                    *_, decision = self.case(
                        end="100", ratings_client=client, evidence={"position_plans": [plan]}
                    )
                    ctx = decision.contextual_review
                    self.assertEqual(ctx["mode"], "ISSUER_REVIEW")
                    self.assertIsNone(ctx["position_plan"])
                    self.assertEqual(ctx["rating_events"][0]["scope"], "ISSUE")
                    self.assertEqual(decision.recommended_reduce_units, 0)
                    self.assertEqual(decision.recommended_add_rub, 0)

    def test_verified_fact_remains_actionable_under_developing_outlook(self):
        watch = action(inn="0000000001", outlook="Развивающийся", released=NOW.date())
        *_, decision = self.case(
            end="100",
            ratings_client=FakeRatingsClient(issuer=(watch,)),
            evidence={"facts": [{"isin": "RISK", "kind": "deterioration", "status": "verified"}]},
        )
        self.assertEqual(decision.contextual_review["mode"], "CREDIT_DETERIORATION")
        self.assertEqual(decision.recommended_reduce_units, 0)

    def test_thin_market_demands_execution_review_instead_of_price_sale(self):
        *_, decision = self.case(thin=True)
        self.assertEqual(decision.action, ManagerAction.URGENT_REVIEW)
        self.assertEqual(decision.recommended_reduce_units, 0)
        self.assertEqual(decision.stress_loss_fraction, Decimal("0.07"))

    def test_missing_benchmark_is_not_assumed_flat(self):
        *_, decision = self.case(benchmark_gap=True)
        self.assertEqual(decision.recommended_reduce_units, 0)
        self.assertEqual(decision.action, ManagerAction.URGENT_REVIEW)

    def test_amortization_requires_cashflow_review(self):
        *_, decision = self.case(faces=True)
        self.assertEqual(decision.contextual_review["mode"], "DATA_REVIEW")
        self.assertEqual(decision.recommended_reduce_units, 0)

    def test_coupon_reset_does_not_trigger_price_stop(self):
        *_, decision = self.case(end="100", corporate="100", government="100")
        self.assertEqual(decision.contextual_review["mode"], "NORMAL")
        self.assertEqual(decision.recommended_reduce_units, 0)

    def test_stale_prices_cannot_size_sale(self):
        *_, decision = self.case(last_age=6)
        self.assertEqual(decision.contextual_review["mode"], "DATA_REVIEW")
        self.assertEqual(decision.recommended_reduce_units, 0)

    def test_owner_exit_blocks_duplicate_sale_despite_broker_lag(self):
        *_, decision = self.case(evidence={"owner_exits": [{"isin": "RISK"}]})
        self.assertEqual(decision.contextual_review["mode"], "OWNER_EXIT_PENDING")
        self.assertEqual(decision.recommended_reduce_units, 0)
        self.assertEqual(decision.recommended_add_rub, 0)

    def test_verified_payment_failure_recommends_full_exit(self):
        *_, decision = self.case(evidence={"facts": [{"isin": "RISK", "kind": "payment_default"}]})
        self.assertEqual(decision.recommended_reduce_units, 10)
        self.assertEqual(decision.stress_loss_fraction, 1)

    def test_conflicting_primary_evidence_blocks_new_risk(self):
        *_, report, decision = self.case(evidence={"facts": [{"isin": "RISK", "kind": "conflict"}]})
        self.assertEqual(decision.action, ManagerAction.URGENT_REVIEW)
        self.assertEqual(report.scenarios[1].invested_cash_rub, 0)

    def test_price_attention_freezes_one_issuer_but_not_unrelated_advisory_cash(self):
        manager, audit, bonds, credit, _, _, context, *_ = self.case()
        base = manager.recommend(audit, bonds, credit)
        first = next(d for d in base.decisions if d.ticker == "RISK")
        other = next(d for d in base.decisions if d.ticker == "OTHER")
        from test_trade_proposal import new_candidate

        base = replace(
            base,
            decisions=(first, other),
            new_bond_candidates=(
                new_candidate(emitter_id=1, amount="1000"),
                replace(new_candidate(emitter_id=3, amount="5000"), isin="NEW", ticker="NEW"),
            ),
        )
        a = dict(
            next(a for a in context.assessments if a["isin"] == "RISK"),
            mode="ISSUER_REVIEW",
            persistent_decline=False,
            protective_level={"action": "ATTENTION", "level": 1, "base": {"price": "95"}},
        )
        scoped = replace(context, assessments=(a,))
        strict = manager.apply_contextual_risk(base, audit, bonds, scoped)
        self.assertEqual(strict.scenarios[1].invested_cash_rub, 0)
        independent = manager.apply_contextual_risk(base, audit, bonds, scoped, advisory_only=True)
        self.assertEqual(
            [x.recommended_add_rub for x in independent.new_bond_candidates], [0, 5000]
        )
        active = manager.apply_contextual_risk(strict, audit, bonds, scoped, advisory_only=True)
        # A previous global pause cleared amounts. Re-plan on current cash just as the CLI does.
        active = manager.apply_bcs_buy_availability(
            active,
            audit,
            bonds,
            {"NEW"},
            include_planned_sale_proceeds=False,
            funding_limit_rub=Decimal(5500),
        )
        active = manager.apply_contextual_risk(active, audit, bonds, scoped, advisory_only=True)
        self.assertEqual(active.scenarios[1].invested_cash_rub, 5000)
        self.assertEqual(active.cash_rub, audit.cash_rub)
        self.assertEqual(active.primary_action, "INVEST_CASH_SELECTIVELY")
        self.assertEqual(
            next(d for d in active.decisions if d.isin == "RISK").recommended_add_rub, 0
        )
        for field in (
            {"mode": "CRITICAL_PROTECTION"},
            {"rating_signals": ["RATING_WATCH"]},
            {"mode": "DATA_REVIEW"},
            {"existing_critical_review": True},
            {"protective_level": {"action": "PROTECTION_REVIEW", "level": 2}},
        ):
            with self.subTest(field=field):
                adverse = replace(context, assessments=({**a, **field},))
                paused = manager.apply_contextual_risk(
                    active, audit, bonds, adverse, advisory_only=True
                )
                self.assertEqual(paused.scenarios[1].invested_cash_rub, 0)

    def test_daily_advisory_uses_only_open_funded_cash_and_skips_frozen_sibling(self):
        from datetime import UTC, datetime
        from types import SimpleNamespace

        from test_trade_proposal import new_candidate

        from invest_agent.domain import Side

        manager, audit, bonds, credit, _, _, context, *_ = self.case(end="100")
        base = manager.recommend(audit, bonds, credit)
        first = next(a for a in context.assessments if a["isin"] == "RISK")
        local = dict(
            first,
            mode="ISSUER_REVIEW",
            persistent_decline=False,
            protective_level={"action": "ATTENTION", "level": 1, "base": {"price": "95"}},
        )
        scoped = replace(context, assessments=(local,))
        sibling = replace(new_candidate(emitter_id=1), comparable_yield_percent=Decimal("29"))
        eligible = replace(new_candidate(emitter_id=3), isin="ALT", ticker="ALT")
        base = replace(base, new_bond_candidates=(sibling, eligible))
        base = manager.apply_contextual_risk(base, audit, bonds, scoped, advisory_only=True)
        for balances, opened, expected in (
            ({}, True, 0),
            ({"T1": Decimal(5000)}, True, 0),
            ({"T1": Decimal(5500)}, False, 0),
            ({"T1": Decimal(5500)}, True, 5000),
        ):
            checks = tuple(
                SimpleNamespace(
                    isin=c.isin,
                    side=Side.BUY,
                    class_code="TQCB",
                    broker_catalog_available=True,
                    trading_is_open=opened,
                    bid=Decimal(99),
                    offer=Decimal(100),
                    lot_size=1,
                    face_value=Decimal(1000),
                    accrued_interest=Decimal(0),
                    blockers=(),
                    quote_observed_at=datetime.now(UTC).isoformat(),
                )
                for c in (sibling, eligible)
            )
            with patch("invest_agent.cli.BcsTradeVerifier") as verifier:
                verifier.return_value.verify_manager_actions.return_value = checks
                result, _ = _apply_bcs_manager_constraints(
                    manager,
                    base,
                    audit,
                    bonds,
                    object(),
                    object(),
                    context=scoped,
                    advisory_only=True,
                    settlement_cash=balances,
                    maximum_buy_quote_age_seconds=60,
                    include_planned_sale_proceeds=False,
                )
            funded = {c.isin: c.recommended_add_rub for c in result.new_bond_candidates}
            self.assertEqual(funded, {sibling.isin: 0, "ALT": expected})

    def test_existing_critical_flag_cannot_be_downgraded_by_market_context(self):
        manager, audit, bonds, _, _, _, context, report, _ = self.case(corporate="70", end="70")
        report = replace(
            report,
            decisions=tuple(
                replace(x, action=ManagerAction.URGENT_REVIEW) if x.ticker == "RISK" else x
                for x in report.decisions
            ),
        )
        checked = manager.apply_contextual_risk(report, audit, bonds, context)
        self.assertEqual(
            next(x for x in checked.decisions if x.ticker == "RISK").action,
            ManagerAction.URGENT_REVIEW,
        )

    def test_instrument_specific_thresholds_never_hide_credit_or_history_gaps(self):
        from invest_agent.protection import merge_protective_context

        manager, audit, bonds, credit, _, _, context, *_ = self.case(end="100")
        base = manager.recommend(audit, bonds, credit)
        original = next(a for a in context.assessments if a["isin"] == "RISK")
        protection = {
            "alerts": [
                {
                    "isin": "RISK",
                    "level": 1,
                    "action": "INDIVIDUAL_POLICY_REVIEW",
                    "base": {"price": "95"},
                    "reasons": [],
                    "limitations": [],
                }
            ]
        }
        original = {**original, "persistent_decline": False}
        for changes, expected in (
            ({}, ManagerAction.DO_NOT_ADD),
            ({"persistent_decline": True}, ManagerAction.URGENT_REVIEW),
            ({"limitations": ["missing"]}, ManagerAction.URGENT_REVIEW),
            ({"mode": "CREDIT_DETERIORATION"}, ManagerAction.URGENT_REVIEW),
        ):
            merged = merge_protective_context(
                replace(context, assessments=({**original, **changes},)), protection
            )
            result = manager.apply_contextual_risk(base, audit, bonds, merged, advisory_only=True)
            actual = next(x for x in result.decisions if x.isin == "RISK")
            self.assertEqual(actual.action, expected)
            self.assertEqual(actual.recommended_add_rub, 0)

    def test_context_survives_bcs_constraints_and_cash_override(self):
        manager, audit, bonds, _, _, _, context, report, _ = self.case(
            evidence={"position_plans": [self.plan(target="6")]}
        )
        with patch("invest_agent.cli.BcsTradeVerifier") as verifier:
            verifier.return_value.verify_manager_actions.return_value = ()
            result, _ = _apply_bcs_manager_constraints(
                manager,
                report,
                audit,
                bonds,
                object(),
                object(),
                context=context,
                cash_override_rub=Decimal("15000"),
            )
        self.assertEqual(
            next(x for x in result.decisions if x.ticker == "RISK").recommended_reduce_units, 4
        )
        self.assertEqual(result.scenarios[1].remaining_cash_rub, Decimal("27000"))

    def plan(self, target="8", initial="10", basis="PROTECTIVE_TRANCHE"):
        return {
            "isin": "RISK",
            "plan_id": "test-plan",
            "reviewer": "codex_analyst",
            "quantity_at_review": initial,
            "target_quantity": target,
            "reference_clean_price": "80",
            "basis": basis,
            "rationale": "Разовый небольшой транш после проверки первичного источника",
            "reviewed_at": (NOW - timedelta(minutes=1)).isoformat(),
            "valid_until": (NOW + timedelta(days=1)).isoformat(),
            "source_urls": ["https://example.test/issuer-release"],
        }

    def test_partial_plan_sells_only_difference_to_target(self):
        *_, decision = self.case(evidence={"position_plans": [self.plan()]})
        self.assertEqual(decision.recommended_reduce_units, 2)
        self.assertEqual(decision.contextual_review["target_remaining_units"], "8")

    def test_inconsistent_hold_and_conflicting_plans_cannot_size_a_sale(self):
        hold = self.plan(target="10", basis="HOLD_REVIEW")
        sale = self.plan(target="6")
        for plans in ([hold, sale], [sale, hold], [dict(hold, target_quantity="6")]):
            with self.subTest(plans=plans), tempfile.TemporaryDirectory() as folder:
                p = Path(folder) / "risk-review.json"
                p.write_text(json.dumps({"schema_version": 1, "position_plans": plans}))
                evidence, _ = load_review_evidence(p, NOW)
                *_, decision = self.case(evidence=evidence)
                self.assertEqual(decision.action, ManagerAction.URGENT_REVIEW)
                self.assertEqual(decision.recommended_reduce_units, 0)
                self.assertEqual(decision.recommended_reduce_rub, 0)

    def test_old_plan_for_another_bond_does_not_override_market_context(self):
        from unittest.mock import Mock

        from invest_agent.risk_context import collect_context

        _, _, bonds, credit, dynamics, histories, *_ = self.case(
            end="70", corporate="70", government="70"
        )
        client = Mock()
        client.fetch_price_history.side_effect = lambda code, **kw: histories[code]
        with tempfile.TemporaryDirectory() as folder:
            p = Path(folder) / "risk-review.json"
            for isin, expected in (("OTHER", "MARKET_REVIEW"), ("RISK", "DATA_REVIEW")):
                expired = dict(self.plan(), isin=isin, valid_until=NOW.isoformat())
                p.write_text(json.dumps({"schema_version": 1, "position_plans": [expired]}))
                context = collect_context(
                    client, Mock(as_of=NOW), bonds, credit, dynamics, RiskReviewPolicy(), p
                )
                row = next(x for x in context.assessments if x["isin"] == "RISK")
                self.assertEqual(row["mode"], expected)

    def test_additional_drop_reopens_review_instead_of_reusing_old_plan(self):
        *_, decision = self.case(end="70", evidence={"position_plans": [self.plan()]})
        self.assertEqual(decision.contextual_review["mode"], "ISSUER_REVIEW")
        self.assertEqual(decision.recommended_reduce_units, 0)

    def test_completed_tranche_is_not_repeated(self):
        *_, decision = self.case(
            evidence={"position_plans": [self.plan(target="10", initial="12")]}
        )
        self.assertEqual(decision.recommended_reduce_units, 0)
        self.assertTrue(decision.contextual_review["plan_completed"])

    def test_new_payment_failure_overrides_partial_plan(self):
        *_, decision = self.case(
            evidence={
                "position_plans": [self.plan()],
                "facts": [{"isin": "RISK", "kind": "payment_default"}],
            }
        )
        self.assertEqual(decision.recommended_reduce_units, 10)
        self.assertEqual(decision.contextual_review["mode"], "VERIFIED_DEFAULT")

    def test_separately_explained_credit_exit_is_allowed(self):
        *_, decision = self.case(
            evidence={"position_plans": [self.plan(target="0", basis="CREDIT_LIQUIDITY")]}
        )
        self.assertEqual(decision.recommended_reduce_units, 10)
        self.assertEqual(decision.contextual_review["mode"], "ANALYST_EXIT")

    def test_expired_or_price_only_full_exit_plans_rejected(self):
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / "review.json"
            for plan in (self.plan(target="0"), {**self.plan(), "valid_until": NOW.isoformat()}):
                path.write_text(json.dumps({"schema_version": 1, "position_plans": [plan]}))
                evidence, gaps = load_review_evidence(path, NOW)
                self.assertEqual(evidence["position_plans"], [])
                self.assertTrue(gaps)

    def test_hold_review_does_not_reset_breach_or_create_sell(self):
        *_, decision = self.case(
            evidence={"position_plans": [self.plan(target="10", basis="HOLD_REVIEW")]}
        )
        self.assertEqual(decision.recommended_reduce_units, 0)
        self.assertEqual(decision.recommended_add_rub, 0)

    def test_reviewed_hold_does_not_require_sale_liquidity(self):
        *_, decision = self.case(
            thin=True,
            evidence={"position_plans": [self.plan(target="10", basis="HOLD_REVIEW")]},
        )
        self.assertEqual(decision.action, ManagerAction.DO_NOT_ADD)
        self.assertEqual(decision.recommended_reduce_units, 0)
        self.assertEqual(decision.recommended_add_rub, 0)

    def test_unexecuted_tranche_still_requires_sale_liquidity(self):
        *_, decision = self.case(thin=True, evidence={"position_plans": [self.plan()]})
        self.assertEqual(decision.action, ManagerAction.URGENT_REVIEW)
        self.assertEqual(decision.recommended_reduce_units, 0)

    def test_completed_tranche_with_thin_book_is_not_reopened(self):
        *_, decision = self.case(
            thin=True,
            evidence={"position_plans": [self.plan(target="10", initial="12")]},
        )
        self.assertEqual(decision.action, ManagerAction.DO_NOT_ADD)
        self.assertTrue(decision.contextual_review["plan_completed"])
        self.assertEqual(decision.recommended_reduce_units, 0)

    def test_thin_book_hold_cannot_clear_an_existing_critical_flag(self):
        manager, audit, bonds, _, _, _, context, report, _ = self.case(
            thin=True,
            evidence={"position_plans": [self.plan(target="10", basis="HOLD_REVIEW")]},
        )
        report = replace(
            report,
            decisions=tuple(
                replace(d, action=ManagerAction.URGENT_REVIEW, contextual_review=None)
                if d.ticker == "RISK"
                else d
                for d in report.decisions
            ),
        )
        checked = manager.apply_contextual_risk(report, audit, bonds, context)
        self.assertEqual(
            next(d for d in checked.decisions if d.ticker == "RISK").action,
            ManagerAction.URGENT_REVIEW,
        )

    def test_bad_or_expired_source_evidence_is_not_credit_fact(self):
        with tempfile.TemporaryDirectory() as folder:
            p = Path(folder) / "risk-review.json"
            p.write_text(
                json.dumps(
                    {
                        "schema_version": 1,
                        "facts": [
                            {
                                "isin": "RISK",
                                "kind": "payment_default",
                                "status": "rumor",
                                "fact": "test",
                                "checked_on": "2026-08-01",
                                "event_date": "2026-08-01",
                                "valid_until": "2026-08-05",
                                "reporting_period": "2026",
                                "source_url": "https://example.test",
                            }
                        ],
                    }
                )
            )
            evidence, gaps = load_review_evidence(p, NOW)
            self.assertEqual(evidence["facts"], [])
            self.assertTrue(gaps)

    def test_index_history_reads_real_board_yield_and_duration(self):
        payload = {
            "history": {
                "columns": ["SECID", "BOARDID", "TRADEDATE", "CLOSE", "DURATION", "YIELD"],
                "data": [["RUCBCPNS", "RTSI", "2026-08-07", 99, 690, 16.5]],
            },
            "history.cursor": {"columns": ["TOTAL", "PAGESIZE"], "data": [[1, 100]]},
        }
        transport = FakeTransport([response(200, payload)])
        history = MoexIssClient(transport=transport, now=lambda: NOW).fetch_price_history(
            "RUCBCPNS",
            board_id="RTSI",
            market="index",
            from_date=NOW.date() - timedelta(days=30),
        )
        self.assertEqual(history.points[0].duration_days, Decimal("690"))
        self.assertEqual(history.points[0].yield_percent, Decimal("16.5"))
        self.assertIn("/markets/index/boards/RTSI/", transport.calls[0]["url"])
