from __future__ import annotations

import tempfile
import unittest
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from pathlib import Path

from test_manager import bond, inputs, rating

from invest_agent.approval import ApprovalViolation
from invest_agent.brokers.bcs import (
    BcsBoard,
    BcsInstrument,
    BcsOrderBook,
    BcsOrderBookLevel,
    BcsQuote,
)
from invest_agent.credit import CreditSignal, RatingBand, SignalSeverity
from invest_agent.domain import PortfolioSnapshot, Side
from invest_agent.manager import (
    ManagerAction,
    ManagerPolicy,
    NewBondManagerDecision,
    PortfolioManager,
)
from invest_agent.policy import InvestmentPolicy
from invest_agent.trade_proposal import (
    CodexConfirmationGate,
    ExactTradeProposalBuilder,
    LocalTradeGateStore,
    TradeProposalError,
    TradeProposalPolicy,
    proposal_as_dict,
    validate_semantic_confirmation,
)

NOW = datetime(2026, 8, 8, 12, 0, tzinfo=UTC)
POLICY_PATH = Path(__file__).parents[1] / "config" / "investment_policy.toml"
ISIN = "RU000A000002"


class FakeBcsClient:
    def __init__(self) -> None:
        self.instrument = BcsInstrument(
            ticker=ISIN,
            isin=ISIN,
            display_name="Тестовый выпуск",
            instrument_type="BONDS",
            boards=(BcsBoard(class_code="TQCB", exchange="MOEX"),),
            primary_board="TQCB",
            trading_currency="RUB",
            settlement_currency="RUB",
            face_value=Decimal("1000"),
            lot_size=1,
            minimum_step=Decimal("0.01"),
            accrued_interest=Decimal("10"),
            scale=2,
            is_blocked=False,
            is_qualified_only=False,
            available_for_unqualified=True,
            coupon_type_name="Постоянный",
        )

    def fetch_instruments_by_isins(self, access_token, isins):
        return (self.instrument,)

    def fetch_quotes(self, access_token, instruments):
        return (
            BcsQuote(
                ticker=ISIN,
                class_code="TQCB",
                observed_at=NOW - timedelta(seconds=10),
                security_trading_status=17,
                currency="RUB",
                bid=Decimal("99.90"),
                offer=Decimal("100.10"),
                last=Decimal("100"),
                bid_yield=Decimal("25"),
                offer_yield=Decimal("24"),
            ),
        )

    def fetch_order_book(self, access_token, **kwargs):
        return BcsOrderBook(
            ticker=ISIN,
            class_code="TQCB",
            observed_at=NOW - timedelta(seconds=8),
            bids=(BcsOrderBookLevel(price=Decimal("99.90"), quantity=100),),
            asks=(BcsOrderBookLevel(price=Decimal("100.10"), quantity=100),),
        )


class MultiFakeBcsClient(FakeBcsClient):
    def fetch_instruments_by_isins(self, access_token, isins):
        return tuple(replace(self.instrument, ticker=isin, isin=isin) for isin in isins)

    def fetch_quotes(self, access_token, instruments):
        template = super().fetch_quotes(access_token, instruments)[0]
        return tuple(
            replace(
                template,
                ticker=ticker,
                class_code=class_code,
            )
            for ticker, class_code in instruments
        )

    def fetch_order_book(self, access_token, **kwargs):
        return replace(
            super().fetch_order_book(access_token, **kwargs),
            ticker=kwargs["ticker"],
            class_code=kwargs["class_code"],
        )


def manager_report_and_snapshot():
    record = bond(ISIN, emitter_id=2, value="21000", yield_percent="28")
    record = replace(record, position=replace(record.position, quantity=Decimal("21")))
    audit, bonds, credit = inputs(
        (record,),
        (
            rating(
                ISIN,
                emitter_id=2,
                band=RatingBand.SPECULATIVE,
                signal=CreditSignal(
                    "SPECULATIVE_RATING",
                    SignalSeverity.WARNING,
                    "рейтинг BB или ниже",
                ),
            ),
        ),
    )
    policy = InvestmentPolicy.from_toml(POLICY_PATH)
    report = PortfolioManager(
        policy,
        replace(
            ManagerPolicy.from_toml(POLICY_PATH),
            max_bond_issuer_share_after_add=Decimal("0.15"),
            minimum_allocation_rub=Decimal("5000"),
            allocation_rounding_rub=Decimal("100"),
            maximum_single_purchase_share_of_cash=Decimal("0.40"),
        ),
        now=lambda: NOW,
    ).recommend(audit, bonds, credit)
    snapshot = PortfolioSnapshot(
        account_ref="bcs:test",
        is_iis=True,
        as_of=NOW,
        cash_rub=Decimal("50000"),
        positions=(record.position,),
    )
    return policy, replace(report, snapshot_digest=snapshot.digest), snapshot


def basket_report_and_snapshot(*, first_value: str = "10000"):
    policy, template, original_snapshot = manager_report_and_snapshot()
    first_amount = Decimal(first_value)
    values = (first_amount, Decimal("100000") - first_amount)
    decisions = tuple(
        replace(
            template.decisions[0],
            ticker=isin,
            isin=isin,
            emitter_id=emitter_id,
            market_value_rub=value,
            issuer_share_of_bonds=value / Decimal("100000"),
            action=ManagerAction.HOLD,
            stress_loss_fraction=Decimal("0.02"),
            comparable_yield_percent=Decimal(yield_percent),
            estimated_unit_value_rub=Decimal("1000"),
            available_units=value / Decimal("1000"),
            recommended_reduce_rub=Decimal("0"),
            recommended_reduce_units=0,
            credit_warning=False,
        )
        for isin, emitter_id, value, yield_percent in (
            (ISIN, 2, values[0], "30"),
            ("RU000A000003", 3, values[1], "10"),
        )
    )
    snapshot = replace(
        original_snapshot,
        positions=tuple(
            replace(
                original_snapshot.positions[0],
                instrument_uid=f"BCS:TQCB:{decision.isin}",
                ticker=decision.isin,
                market_value_rub=decision.market_value_rub,
                quantity=decision.available_units,
            )
            for decision in decisions
        ),
    )
    report = replace(
        template,
        snapshot_digest=snapshot.digest,
        total_value_rub=Decimal("150000"),
        managed_value_rub=Decimal("150000"),
        bond_value_rub=Decimal("100000"),
        decisions=decisions,
        new_bond_candidates=(),
        scenarios=tuple(
            replace(scenario, comparable_bond_yield_percent=Decimal("99"))
            for scenario in template.scenarios
        ),
    )
    return policy, report, snapshot


def new_candidate(*, amount: str = "12000", emitter_id: int = 4):
    return NewBondManagerDecision(
        ticker="RU000A000004",
        isin="RU000A000004",
        name="Новый выпуск",
        emitter_id=emitter_id,
        emitter_name="Новый эмитент",
        current_issuer_share_of_bonds=Decimal("0"),
        broad_rating_band=RatingBand.HIGHEST,
        stress_loss_fraction=Decimal("0.02"),
        comparable_yield_percent=Decimal("20"),
        duration_days=Decimal("500"),
        estimated_lot_cost_rub=Decimal("1011"),
        reference_buy_price_percent=Decimal("100.10"),
        turnover_today_rub=Decimal("1000000"),
        ranking_score=Decimal("20"),
        recommended_add_rub=Decimal(amount),
        reasons=("покупка по проверенному лимиту",),
        bcs_availability_verified=True,
        moex_security_url="https://example.test/security",
        moex_market_url="https://example.test/market",
    )


class ExactTradeProposalTests(unittest.TestCase):
    def test_explicit_sale_floors_bind_prices_and_do_not_create_authority(self):
        from invest_agent.cli import _sale_floors

        policy, report, snapshot = basket_report_and_snapshot()
        decisions = tuple(
            replace(
                d,
                action=ManagerAction.REDUCE_RISK,
                recommended_reduce_units=n,
                recommended_reduce_rub=Decimal(1000 * n),
            )
            for d, n in zip(report.decisions, (8, 1), strict=True)
        )
        report = replace(report, decisions=decisions)
        builder = ExactTradeProposalBuilder(
            client=MultiFakeBcsClient(),
            investment_policy=policy,
            manager_policy=ManagerPolicy.from_toml(POLICY_PATH),
            proposal_policy=TradeProposalPolicy.from_toml(POLICY_PATH),
            now=lambda: NOW,
        )
        first, second = decisions
        terms = _sale_floors([f"{first.isin}:8:99.89", f"{second.isin}:1:99.88"])
        actions = tuple((d.isin, Side.SELL) for d in decisions)

        def build(limits, sides=actions):
            return builder.build_manager_actions(
                report=report,
                snapshot=snapshot,
                access_token=object(),
                actions=sides,
                sale_floors=limits,
            )

        proposal = build(terms)
        for order in proposal.orders:
            self.assertEqual((order.quantity_units, order.limit_price), terms[order.ticker])
            self.assertEqual(order.reference_price, Decimal("99.90"))
        with self.assertRaises(TradeProposalError):
            build(terms, ((first.isin, Side.BUY), (second.isin, Side.SELL)))
        with self.assertRaises(TradeProposalError):
            build({first.isin: terms[first.isin]})
        for bad in ((9, "99.89"), (7, "99.89"), (8, "99.855"), (8, "NaN")):
            with self.subTest(bad=bad), self.assertRaises(TradeProposalError):
                build({**terms, first.isin: (bad[0], Decimal(bad[1]))})
        resting = {**terms, first.isin: (8, Decimal("99.91"))}
        waiting = build(resting)
        self.assertEqual(waiting.orders[0].limit_price, Decimal("99.91"))
        self.assertEqual(waiting.orders[0].quantity_units, 8)
        self.assertEqual(waiting.orders[0].reference_price, Decimal("99.90"))
        self.assertNotEqual(proposal.digest, waiting.digest)
        strict = ExactTradeProposalBuilder(
            client=MultiFakeBcsClient(),
            investment_policy=policy,
            manager_policy=ManagerPolicy.from_toml(POLICY_PATH),
            proposal_policy=replace(
                TradeProposalPolicy.from_toml(POLICY_PATH),
                allow_resting_limit_orders_without_depth=False,
            ),
            now=lambda: NOW,
        )
        with self.assertRaises(TradeProposalError):
            strict.build_manager_actions(
                report=report,
                snapshot=snapshot,
                access_token=object(),
                actions=actions,
                sale_floors=resting,
            )
        with tempfile.TemporaryDirectory() as d:
            store = LocalTradeGateStore(Path(d))
            store.save_proposal(proposal)
            self.assertFalse(store.approval_exists(proposal.digest))
            gate = CodexConfirmationGate(store=store, approval_ttl_seconds=600, now=lambda: NOW)
            with self.assertRaises(ApprovalViolation):
                gate.confirm_semantic(proposal_digest=proposal.digest, user_message="давай")
            receipt = gate.confirm_semantic(
                proposal_digest=proposal.digest,
                user_message="согласен на продажу",
            )
            self.assertFalse(receipt.orders_created)

    def _build_basket(self, report, snapshot, actions):
        return ExactTradeProposalBuilder(
            client=MultiFakeBcsClient(),
            investment_policy=InvestmentPolicy.from_toml(POLICY_PATH),
            manager_policy=ManagerPolicy.from_toml(POLICY_PATH),
            proposal_policy=TradeProposalPolicy.from_toml(POLICY_PATH),
            now=lambda: NOW,
        ).build_manager_actions(
            report=report,
            snapshot=snapshot,
            access_token=object(),
            actions=actions,
        )

    def test_exact_buy_yield_ignores_unselected_sales_and_other_buys(self) -> None:
        _, report, snapshot = basket_report_and_snapshot()
        first, second = report.decisions
        report = replace(
            report,
            decisions=(
                replace(first, recommended_reduce_rub=Decimal("5000")),
                replace(second, recommended_add_rub=Decimal("20000")),
            ),
            new_bond_candidates=(new_candidate(),),
        )

        proposal = self._build_basket(report, snapshot, (("RU000A000004", Side.BUY),))

        spent = proposal.orders[0].estimated_cash_rub
        self.assertEqual(spent, Decimal("11121"))
        self.assertEqual(
            proposal.projected_annual_return,
            (Decimal("1200000") + spent * 20) / (Decimal("100000") + spent) / 100,
        )
        self.assertIn(
            "comparable yield coverage after exact orders: 100.00%; unobserved yields are excluded",
            proposal.rationale,
        )

    def test_reprice_checks_issuer_limit_with_fresh_values(self):
        from invest_agent.executor import ExecutionViolation, _check_repriced_risk

        policy, report, snapshot = basket_report_and_snapshot()
        report = replace(report, new_bond_candidates=(new_candidate(),))
        package = self._build_basket(report, snapshot, (("RU000A000004", Side.BUY),))
        _check_repriced_risk(package, snapshot, policy.maximum_drawdown)
        lower = replace(
            snapshot,
            positions=tuple(
                replace(p, market_value_rub=p.market_value_rub / 2) for p in snapshot.positions
            ),
        )
        with self.assertRaisesRegex(ExecutionViolation, "issuer budget"):
            _check_repriced_risk(package, lower, policy.maximum_drawdown)

    def test_partial_sell_yield_uses_removed_units_not_sale_proceeds(self) -> None:
        _, report, snapshot = basket_report_and_snapshot()
        report = replace(
            report,
            decisions=(
                replace(report.decisions[0], recommended_reduce_rub=Decimal("3000")),
                report.decisions[1],
            ),
        )

        proposal = self._build_basket(report, snapshot, ((ISIN, Side.SELL),))

        self.assertEqual(proposal.orders[0].quantity_units, 3)
        self.assertEqual(proposal.orders[0].estimated_cash_rub, Decimal("3027"))
        self.assertEqual(proposal.projected_annual_return, Decimal("1110000") / 97000 / 100)
        self.assertEqual(proposal.projected_stress_loss, Decimal("1940") / 150027)

    def test_exact_yield_excludes_unobserved_floaters_from_denominator(self) -> None:
        _, report, snapshot = basket_report_and_snapshot()
        report = replace(
            report,
            decisions=(
                report.decisions[0],
                replace(report.decisions[1], comparable_yield_percent=None),
            ),
            new_bond_candidates=(new_candidate(),),
        )

        proposal = self._build_basket(report, snapshot, (("RU000A000004", Side.BUY),))

        self.assertEqual(proposal.projected_annual_return, Decimal("522420") / 21121 / 100)
        self.assertIn(
            "comparable yield coverage after exact orders: 19.01%; unobserved yields are excluded",
            proposal.rationale,
        )

    def test_new_issuer_cap_uses_sleeve_after_selected_sales(self) -> None:
        _, report, snapshot = basket_report_and_snapshot()
        report = replace(
            report,
            decisions=(
                report.decisions[0],
                replace(report.decisions[1], recommended_reduce_rub=Decimal("20000")),
            ),
            new_bond_candidates=(new_candidate(amount="17000"),),
        )

        with self.assertRaisesRegex(TradeProposalError, "concentration limit"):
            self._build_basket(
                report,
                snapshot,
                (("RU000A000003", Side.SELL), ("RU000A000004", Side.BUY)),
            )

    def test_buy_of_sibling_issue_uses_aggregated_issuer_exposure(self) -> None:
        _, report, snapshot = basket_report_and_snapshot(first_value="14000")
        report = replace(report, new_bond_candidates=(new_candidate(amount="5000", emitter_id=2),))

        with self.assertRaisesRegex(TradeProposalError, "concentration limit"):
            self._build_basket(report, snapshot, (("RU000A000004", Side.BUY),))

    def test_new_issuer_stress_cap_applies_below_concentration_limit(self) -> None:
        _, report, snapshot = basket_report_and_snapshot()
        report = replace(
            report,
            new_bond_candidates=(
                replace(new_candidate(amount="5000"), stress_loss_fraction=Decimal("0.7")),
            ),
        )

        with self.assertRaisesRegex(TradeProposalError, "credit stress limit"):
            self._build_basket(report, snapshot, (("RU000A000004", Side.BUY),))

    def test_buy_only_cannot_skip_still_required_risk_reduction(self) -> None:
        _, report, snapshot = basket_report_and_snapshot(first_value="4000")
        report = replace(
            report,
            decisions=(
                replace(
                    report.decisions[0],
                    action=ManagerAction.REDUCE_RISK,
                    recommended_reduce_rub=Decimal("1000"),
                    stress_loss_fraction=Decimal("0.7"),
                ),
                report.decisions[1],
            ),
            new_bond_candidates=(new_candidate(amount="5000"),),
        )

        with self.assertRaisesRegex(TradeProposalError, "credit stress limit"):
            self._build_basket(report, snapshot, (("RU000A000004", Side.BUY),))

    def test_funded_dilution_satisfies_old_risk_without_selling(self) -> None:
        _, report, snapshot = basket_report_and_snapshot(first_value="16000")
        report = replace(
            report,
            decisions=(
                replace(
                    report.decisions[0],
                    action=ManagerAction.REDUCE_RISK,
                    recommended_reduce_rub=Decimal("1000"),
                    stress_loss_fraction=Decimal("0.15"),
                ),
                report.decisions[1],
            ),
            new_bond_candidates=(new_candidate(),),
        )

        proposal = self._build_basket(report, snapshot, (("RU000A000004", Side.BUY),))

        self.assertEqual(len(proposal.orders), 1)
        self.assertEqual(proposal.orders[0].side, Side.BUY)

    def test_warning_without_reduce_action_still_needs_sufficient_exact_dilution(self):
        _, report, snapshot = basket_report_and_snapshot(first_value="16000")
        report = replace(
            report,
            decisions=(
                replace(
                    report.decisions[0],
                    action=ManagerAction.DO_NOT_ADD,
                    credit_warning=True,
                    stress_loss_fraction=Decimal("0.15"),
                ),
                report.decisions[1],
            ),
            new_bond_candidates=(new_candidate(amount="2000"),),
        )
        with self.assertRaisesRegex(TradeProposalError, "concentration limit"):
            self._build_basket(report, snapshot, (("RU000A000004", Side.BUY),))

    def test_sell_only_can_partially_reduce_an_overconcentrated_risky_issuer(self) -> None:
        _, report, snapshot = basket_report_and_snapshot(first_value="40000")
        report = replace(
            report,
            decisions=(
                replace(
                    report.decisions[0],
                    action=ManagerAction.REDUCE_RISK,
                    recommended_reduce_rub=Decimal("1000"),
                    stress_loss_fraction=Decimal("0.15"),
                ),
                report.decisions[1],
            ),
        )

        proposal = self._build_basket(report, snapshot, ((ISIN, Side.SELL),))

        self.assertEqual(proposal.orders[0].quantity_units, 1)

    def test_exact_issuer_guard_uses_injected_policy_limit(self) -> None:
        policy, report, snapshot = basket_report_and_snapshot()
        report = replace(report, new_bond_candidates=(new_candidate(),))
        builder = ExactTradeProposalBuilder(
            client=MultiFakeBcsClient(),
            investment_policy=policy,
            manager_policy=replace(
                ManagerPolicy.from_toml(POLICY_PATH),
                max_bond_issuer_share_after_add=Decimal("0.10"),
            ),
            proposal_policy=TradeProposalPolicy.from_toml(POLICY_PATH),
            now=lambda: NOW,
        )

        with self.assertRaisesRegex(TradeProposalError, "concentration limit"):
            builder.build_manager_action(
                report=report,
                snapshot=snapshot,
                access_token=object(),
                isin="RU000A000004",
                side=Side.BUY,
            )

    def test_multiline_confirmation_allows_unrelated_followup_request(self) -> None:
        normalized = validate_semantic_confirmation(
            "Подтверждаю выставление обеих предложенных заявок на покупку\n\n"
            "И убери технический термин из интерфейса"
        )

        self.assertEqual(
            normalized,
            "подтверждаю выставление обеих предложенных заявок на покупку",
        )

    def test_multiline_confirmation_rejects_later_trade_negation(self) -> None:
        with self.assertRaisesRegex(ApprovalViolation, "contradicts"):
            validate_semantic_confirmation(
                "Подтверждаю выставление обеих предложенных заявок на покупку\n\n"
                "Но покупки не выставляй"
            )

    def test_both_requires_exactly_two_orders_before_approval_is_saved(self) -> None:
        _, report, snapshot = basket_report_and_snapshot()
        candidates = tuple(
            replace(new_candidate(emitter_id=i), isin=f"RU000A00000{i}", ticker=f"RU000A00000{i}")
            for i in (4, 5, 6)
        )
        for count in (1, 2, 3):
            proposal = self._build_basket(
                replace(report, new_bond_candidates=candidates[:count]),
                snapshot,
                tuple((candidate.isin, Side.BUY) for candidate in candidates[:count]),
            )
            self.assertEqual(len(proposal.orders), count)
            for message in (
                "Подтверждаю выставление обеих заявок",
                "Да, одобряю выставление ОБЕИХ предложенных заявок на покупку!\nУпрости интерфейс",
            ):
                with self.subTest(count=count, message=message), tempfile.TemporaryDirectory() as d:
                    store = LocalTradeGateStore(Path(d))
                    store.save_proposal(proposal)
                    gate = CodexConfirmationGate(
                        store=store, approval_ttl_seconds=600, now=lambda: NOW
                    )
                    if count != 2:
                        with self.assertRaisesRegex(ApprovalViolation, "order count"):
                            gate.confirm_semantic(
                                proposal_digest=proposal.digest, user_message=message
                            )
                        self.assertFalse(store.approval_exists(proposal.digest))
                        continue
                    with self.assertRaisesRegex(ApprovalViolation, "side"):
                        gate.confirm_semantic(
                            proposal_digest=proposal.digest,
                            user_message="Подтверждаю выставление обеих заявок на продажу",
                        )
                    receipt = gate.confirm_semantic(
                        proposal_digest=proposal.digest, user_message=message
                    )
                    self.assertEqual(receipt.approval.proposal_digest, proposal.digest)
                    self.assertFalse(receipt.orders_created)

    def test_counted_confirmation_rejects_veto_and_unsupported_counts(self) -> None:
        both = "Подтверждаю выставление обеих заявок"
        for message in (
            f"{both}\nОтменяю",
            f"Стоп\n{both}",
            f"{both}\nНе выставляй",
            f"{both}, если успеем",
            f"{both}?",
            f"«{both}»",
            "Подтверждаю выставление 2 заявок",
            "Подтверждаю выставление двух заявок",
            "Подтверждаю выставление трёх заявок",
            "Подтверждаю выставление одной заявки",
        ):
            with self.subTest(message=message), self.assertRaises(ApprovalViolation):
                validate_semantic_confirmation(message)

    def test_explicit_zakupai_verb_authorizes_buys(self) -> None:
        self.assertEqual(validate_semantic_confirmation("Да ок закупай"), "да ок закупай")

    def test_zakupai_still_rejects_negation_or_conditions(self) -> None:
        for message in (
            "не закупай",
            "закупай если цена упадет",
            "закупай?",
            "Да ок закупай\nНо покупки не выставляй",
        ):
            with self.subTest(message=message), self.assertRaises(ApprovalViolation):
                validate_semantic_confirmation(message)

    def test_directional_trade_verb_is_enough_for_exact_bound_proposal(self) -> None:
        self.assertEqual(
            validate_semantic_confirmation("покупаем давай"),
            "покупаем давай",
        )
        self.assertEqual(validate_semantic_confirmation("продаем"), "продаем")
        self.assertEqual(validate_semantic_confirmation("докупай"), "докупай")
        with self.assertRaises(ApprovalViolation):
            validate_semantic_confirmation("Купить остаток?\nНе отправляй заявки\nПеревыставляй")
        for ambiguous in ("давай", "ок", "готово"):
            with self.subTest(ambiguous=ambiguous), self.assertRaises(ApprovalViolation):
                validate_semantic_confirmation(ambiguous)

    def test_builds_one_digest_for_multiple_exact_orders(self) -> None:
        second_isin = "RU000A000003"
        first = bond(ISIN, emitter_id=2, value="20000", yield_percent="28")
        second = bond(second_isin, emitter_id=3, value="20000", yield_percent="27")
        records = tuple(
            replace(record, position=replace(record.position, quantity=Decimal("20")))
            for record in (first, second)
        )
        audit, bonds, credit = inputs(
            records,
            tuple(
                rating(
                    record.moex.facts.isin,
                    emitter_id=record.emitter.emitter_id,
                    band=RatingBand.SPECULATIVE,
                    signal=CreditSignal(
                        "SPECULATIVE_RATING",
                        SignalSeverity.WARNING,
                        "рейтинг BB или ниже",
                    ),
                )
                for record in records
            ),
        )
        policy = InvestmentPolicy.from_toml(POLICY_PATH)
        report = PortfolioManager(
            policy,
            replace(
                ManagerPolicy.from_toml(POLICY_PATH),
                max_bond_issuer_share_after_add=Decimal("0.15"),
                minimum_allocation_rub=Decimal("5000"),
                allocation_rounding_rub=Decimal("100"),
                maximum_single_purchase_share_of_cash=Decimal("0.40"),
            ),
            now=lambda: NOW,
        ).recommend(audit, bonds, credit)
        snapshot = PortfolioSnapshot(
            account_ref="bcs:test",
            is_iis=True,
            as_of=NOW,
            cash_rub=Decimal("50000"),
            positions=tuple(record.position for record in records),
        )
        report = replace(report, snapshot_digest=snapshot.digest)

        proposal = ExactTradeProposalBuilder(
            client=MultiFakeBcsClient(),
            investment_policy=policy,
            proposal_policy=TradeProposalPolicy.from_toml(POLICY_PATH),
            now=lambda: NOW,
        ).build_manager_actions(
            report=report,
            snapshot=snapshot,
            access_token=object(),
            actions=((ISIN, Side.SELL), (second_isin, Side.SELL)),
        )

        self.assertEqual(len(proposal.orders), 2)
        self.assertEqual({order.ticker for order in proposal.orders}, {ISIN, second_isin})
        self.assertEqual(len(proposal.digest), 64)

    def test_builds_exact_lots_price_validity_and_digest(self) -> None:
        policy, report, snapshot = manager_report_and_snapshot()

        proposal = ExactTradeProposalBuilder(
            client=FakeBcsClient(),
            investment_policy=policy,
            proposal_policy=TradeProposalPolicy.from_toml(POLICY_PATH),
            now=lambda: NOW,
        ).build_manager_action(
            report=report,
            snapshot=snapshot,
            access_token=object(),
            isin=ISIN,
            side=Side.SELL,
        )

        order = proposal.orders[0]
        self.assertEqual(order.limit_price, Decimal("99.90"))
        self.assertEqual(order.lots, 21)
        self.assertEqual(order.quantity_units, 21)
        self.assertEqual(order.estimated_cash_rub, Decimal("21189.00"))
        self.assertEqual(proposal.expires_at, NOW + timedelta(minutes=10))
        self.assertEqual(order.order_valid_until, NOW + timedelta(hours=1))
        self.assertEqual(len(proposal.digest), 64)

    def test_codex_confirmation_requires_explicit_semantics_and_is_one_time(self) -> None:
        policy, report, snapshot = manager_report_and_snapshot()
        proposal = ExactTradeProposalBuilder(
            client=FakeBcsClient(),
            investment_policy=policy,
            proposal_policy=TradeProposalPolicy.from_toml(POLICY_PATH),
            now=lambda: NOW,
        ).build_manager_action(
            report=report,
            snapshot=snapshot,
            access_token=object(),
            isin=ISIN,
            side=Side.SELL,
        )
        with tempfile.TemporaryDirectory() as directory:
            store = LocalTradeGateStore(Path(directory))
            store.save_proposal(proposal)
            gate = CodexConfirmationGate(
                store=store,
                approval_ttl_seconds=600,
                now=lambda: NOW + timedelta(minutes=1),
            )
            with self.assertRaisesRegex(ApprovalViolation, "explicitly authorize"):
                gate.confirm_semantic(
                    proposal_digest=proposal.digest,
                    user_message="давай",
                )

            receipt = gate.confirm_semantic(
                proposal_digest=proposal.digest,
                user_message=("Подтверждаю выставление всех предложенных заявок"),
            )

            self.assertEqual(receipt.state, "APPROVED_AWAITING_ISOLATED_EXECUTOR")
            self.assertFalse(receipt.orders_created)
            with self.assertRaisesRegex(ApprovalViolation, "already confirmed"):
                gate.confirm_semantic(
                    proposal_digest=proposal.digest,
                    user_message=("Подтверждаю выставление всех предложенных заявок"),
                )

    def test_semantic_confirmation_needs_no_digest_and_binds_active_package(self) -> None:
        policy, report, snapshot = manager_report_and_snapshot()
        proposal = ExactTradeProposalBuilder(
            client=FakeBcsClient(),
            investment_policy=policy,
            proposal_policy=TradeProposalPolicy.from_toml(POLICY_PATH),
            now=lambda: NOW,
        ).build_manager_action(
            report=report,
            snapshot=snapshot,
            access_token=object(),
            isin=ISIN,
            side=Side.SELL,
        )
        with tempfile.TemporaryDirectory() as directory:
            store = LocalTradeGateStore(Path(directory))
            store.save_proposal(proposal)
            gate = CodexConfirmationGate(
                store=store,
                approval_ttl_seconds=600,
                now=lambda: NOW + timedelta(minutes=1),
            )

            receipt = gate.confirm_semantic(
                proposal_digest=proposal.digest,
                user_message="Да, продаем предложенные позиции",
            )

        self.assertEqual(receipt.confirmation_mode, "CODEX_SEMANTIC")
        self.assertIsNotNone(receipt.confirmation_evidence_digest)
        self.assertNotIn(proposal.digest, "Да, продаем предложенные позиции")

    def test_semantic_confirmation_rejects_acknowledgement_question_and_wrong_side(self) -> None:
        policy, report, snapshot = manager_report_and_snapshot()
        proposal = ExactTradeProposalBuilder(
            client=FakeBcsClient(),
            investment_policy=policy,
            proposal_policy=TradeProposalPolicy.from_toml(POLICY_PATH),
            now=lambda: NOW,
        ).build_manager_action(
            report=report,
            snapshot=snapshot,
            access_token=object(),
            isin=ISIN,
            side=Side.SELL,
        )
        for message in (
            "Статистика покупок",
            "Обсудим покупку завтра",
            "Покупаем\nСтоп",
            "Продаем\nСтоп",
            "Подтверждаю улучшение отчёта о продажах",
            "Одобряю улучшение IMP-001\nПродаем",
            "докупай",
            "Продаем\nПередумал",
            "давай",
            "подтверждаю анализ",
            "продаем этот пакет?",
            "покупаем пакет",
            "подтверждаю пакет при условии другой цены",
            "подтверждаю продажу пакета на 5 лотов",
        ):
            with self.subTest(message=message), tempfile.TemporaryDirectory() as directory:
                store = LocalTradeGateStore(Path(directory))
                store.save_proposal(proposal)
                gate = CodexConfirmationGate(
                    store=store,
                    approval_ttl_seconds=600,
                    now=lambda: NOW + timedelta(minutes=1),
                )

                with self.assertRaises(ApprovalViolation):
                    gate.confirm_semantic(
                        proposal_digest=proposal.digest,
                        user_message=message,
                    )

    def test_short_consent_binds_only_the_explicit_side_once(self) -> None:
        _, report, snapshot = manager_report_and_snapshot()
        proposal = self._build_basket(report, snapshot, ((ISIN, Side.SELL),))
        with tempfile.TemporaryDirectory() as directory:
            store = LocalTradeGateStore(Path(directory))
            store.save_proposal(proposal)
            gate = CodexConfirmationGate(store=store, approval_ttl_seconds=600, now=lambda: NOW)
            for message in (
                "согласен",
                "всё понятно",
                "упрости подтверждение",
                "согласен на покупку",
                "согласен на продажу?",
                "согласен на продажу части",
                "согласен на продажу\nстоп",
                "давай",
                "ок",
                "не согласен на продажу",
                "согласен на продажу если цена вырастет",
                "согласен на продажу и покупку",
                "упрости это правило\nне продавай\nсогласен на продажу",
            ):
                with self.subTest(message=message), self.assertRaises(ApprovalViolation):
                    gate.confirm_semantic(proposal_digest=proposal.digest, user_message=message)
                self.assertFalse(store.approval_exists(proposal.digest))
            consent = "Упрости интерфейс.\n\nСогласен на продажу"
            receipt = gate.confirm_semantic(proposal_digest=proposal.digest, user_message=consent)
            self.assertEqual(receipt.approval.proposal_digest, proposal.digest)
            self.assertFalse(receipt.orders_created)
            with self.assertRaises(ApprovalViolation):
                gate.confirm_semantic(proposal_digest=proposal.digest, user_message=consent)

    def test_short_consent_requires_an_explicit_action(self) -> None:
        for phrase in ("согласен на продажу", "я согласна на покупку"):
            self.assertEqual(validate_semantic_confirmation(phrase), phrase)
        self.assertEqual(
            validate_semantic_confirmation("упрости подтверждение\n\nсогласен на продажу "),
            "согласен на продажу",
        )

    def test_semantic_confirmation_targets_only_latest_active_package(self) -> None:
        policy, report, snapshot = manager_report_and_snapshot()
        first = ExactTradeProposalBuilder(
            client=FakeBcsClient(),
            investment_policy=policy,
            proposal_policy=TradeProposalPolicy.from_toml(POLICY_PATH),
            now=lambda: NOW,
        ).build_manager_action(
            report=report,
            snapshot=snapshot,
            access_token=object(),
            isin=ISIN,
            side=Side.SELL,
        )
        second = replace(first, proposal_id="newer-proposal")
        with tempfile.TemporaryDirectory() as directory:
            store = LocalTradeGateStore(Path(directory))
            store.save_proposal(first)
            store.save_proposal(second)
            gate = CodexConfirmationGate(
                store=store,
                approval_ttl_seconds=600,
                now=lambda: NOW + timedelta(minutes=1),
            )

            with self.assertRaisesRegex(ApprovalViolation, "active proposal"):
                gate.confirm_semantic(
                    proposal_digest=first.digest,
                    user_message="Да, продаем предложенные позиции",
                )

    def test_confirmation_examples_avoid_package_wording(self) -> None:
        policy, report, snapshot = manager_report_and_snapshot()
        proposal = ExactTradeProposalBuilder(
            client=FakeBcsClient(),
            investment_policy=policy,
            proposal_policy=TradeProposalPolicy.from_toml(POLICY_PATH),
            now=lambda: NOW,
        ).build_manager_action(
            report=report,
            snapshot=snapshot,
            access_token=object(),
            isin=ISIN,
            side=Side.SELL,
        )

        examples = proposal_as_dict(proposal)["confirmation_examples"]

        self.assertTrue(examples)
        self.assertTrue(all("пакет" not in example.casefold() for example in examples))

    def test_resting_limit_keeps_full_lots_beyond_displayed_units(self) -> None:
        policy, report, snapshot = manager_report_and_snapshot()
        client = FakeBcsClient()
        original = client.fetch_order_book

        def shallow_book(access_token, **kwargs):
            book = original(access_token, **kwargs)
            return replace(
                book,
                bids=(BcsOrderBookLevel(price=Decimal("99.90"), quantity=5),),
            )

        client.fetch_order_book = shallow_book
        proposal = ExactTradeProposalBuilder(
            client=client,
            investment_policy=policy,
            proposal_policy=TradeProposalPolicy.from_toml(POLICY_PATH),
            now=lambda: NOW,
        ).build_manager_action(
            report=report,
            snapshot=snapshot,
            access_token=object(),
            isin=ISIN,
            side=Side.SELL,
        )

        self.assertEqual(proposal.orders[0].lots, 21)
        self.assertEqual(proposal.orders[0].quantity_units, 21)

    def test_each_quote_and_book_must_be_fresh_even_for_resting_limits(self) -> None:
        policy, report, snapshot = manager_report_and_snapshot()
        for allow_resting in (False, True):
            for stale_source in ("quote", "book"):
                for age_seconds in (61, -6):
                    with self.subTest(
                        allow_resting=allow_resting,
                        stale_source=stale_source,
                        age_seconds=age_seconds,
                    ):
                        client = FakeBcsClient()
                        stale_at = NOW - timedelta(seconds=age_seconds)
                        if stale_source == "quote":
                            quote = client.fetch_quotes(None, ())[0]
                            client.fetch_quotes = lambda *args, quote=quote, at=stale_at: (
                                replace(quote, observed_at=at),
                            )
                        else:
                            book = client.fetch_order_book(None)
                            client.fetch_order_book = lambda *args, book=book, at=stale_at, **kw: (
                                replace(book, observed_at=at)
                            )
                        builder = ExactTradeProposalBuilder(
                            client=client,
                            investment_policy=policy,
                            proposal_policy=replace(
                                TradeProposalPolicy.from_toml(POLICY_PATH),
                                allow_resting_limit_orders_without_depth=allow_resting,
                            ),
                            now=lambda: NOW,
                        )

                        with self.assertRaisesRegex(TradeProposalError, "stale"):
                            builder.build_manager_action(
                                report=report,
                                snapshot=snapshot,
                                access_token=object(),
                                isin=ISIN,
                                side=Side.SELL,
                            )

    def test_fresh_resting_limit_uses_quote_when_book_has_no_depth(self) -> None:
        policy, report, snapshot = manager_report_and_snapshot()
        client = FakeBcsClient()
        book = client.fetch_order_book(None)
        client.fetch_order_book = lambda *args, **kwargs: replace(book, bids=(), asks=())

        proposal = ExactTradeProposalBuilder(
            client=client,
            investment_policy=policy,
            proposal_policy=TradeProposalPolicy.from_toml(POLICY_PATH),
            now=lambda: NOW,
        ).build_manager_action(
            report=report,
            snapshot=snapshot,
            access_token=object(),
            isin=ISIN,
            side=Side.SELL,
        )

        self.assertEqual(proposal.orders[0].lots, 21)
        self.assertEqual(proposal.orders[0].limit_price, Decimal("99.90"))
        self.assertEqual(proposal.orders[0].quote_observed_at, NOW - timedelta(seconds=10))


if __name__ == "__main__":
    unittest.main()
