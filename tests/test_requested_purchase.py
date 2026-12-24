from __future__ import annotations

import json
import tempfile
import unittest
import uuid
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch

from test_executor import proposal as fake_proposal
from test_trade_proposal import (
    ISIN,
    NOW,
    POLICY_PATH,
    FakeBcsClient,
    MultiFakeBcsClient,
    basket_report_and_snapshot,
    new_candidate,
)

from invest_agent.approval import ApprovalViolation
from invest_agent.domain import Side
from invest_agent.executor import LocalExecutionStore
from invest_agent.market_observation import validate_market_observation
from invest_agent.requested_purchase import (
    build_requested_purchase,
    cancel_purchase_request,
    prior_requested_proposal,
    read_purchase_request,
    reusable_requested_proposal,
    saved_purchase_status,
)
from invest_agent.trade_proposal import (
    CodexConfirmationGate,
    ExactTradeProposalBuilder,
    LocalTradeGateStore,
    RequestedBuy,
    TradeProposalError,
    TradeProposalPolicy,
    validate_semantic_confirmation,
)


def saved_request(directory, *, now=NOW):
    root = Path(directory)
    path = root / "request.json"
    store = LocalTradeGateStore(root / "state")
    package = fake_proposal()
    order = replace(
        package.orders[0],
        quote_observed_at=now,
        order_valid_until=now + timedelta(hours=1),
    )
    package = replace(
        package,
        created_at=now,
        expires_at=now + timedelta(minutes=10),
        orders=(order,),
    )
    path.write_text(
        json.dumps(
            {
                "request_id": str(uuid.uuid4()),
                "expires_at": order.order_valid_until.isoformat(),
                "buys": [
                    {
                        "isin": order.ticker,
                        "units": order.quantity_units,
                        "limit_price": str(order.limit_price),
                    }
                ],
            }
        )
    )
    request_id, digest, _, _ = read_purchase_request(path)
    store.save_proposal(package)
    store._atomic_json(
        store.root / "requests" / f"{request_id}.json",
        {
            "request_digest": digest,
            "proposal_digest": package.digest,
        },
    )
    return path, store, package


class SavedPurchaseStatusTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.path, self.store, self.package = saved_request(directory.name)
        self.gate = CodexConfirmationGate(
            store=self.store,
            approval_ttl_seconds=60,
            now=lambda: NOW,
        )
        self.executions = LocalExecutionStore(self.store.root / "executions")

    def approve(self):
        return self.gate.confirm_semantic(
            proposal_digest=self.package.digest,
            user_message="Покупаем предложенные активы",
        )

    def read(self, seconds=0):
        return saved_purchase_status(self.path, self.store, now=NOW + timedelta(seconds=seconds))

    def test_only_active_unapproved_package_has_confirmation_examples(self):
        pending = self.read()
        self.assertEqual(pending["state"], "PENDING_EXPLICIT_CONFIRMATION")
        self.assertTrue(pending["confirmation_examples"])
        receipt = self.approve()
        with patch.object(self.store, "save_approval") as save:
            for _ in range(2):
                result = self.read()
                self.assertEqual(result["state"], receipt.state)
                self.assertTrue(result["approval_already_recorded"])
                self.assertFalse(result["orders_created"])
                self.assertNotIn("confirmation_examples", result)
            save.assert_not_called()
        with self.assertRaisesRegex(ApprovalViolation, "already confirmed"):
            self.approve()
        self.assertEqual(self.read(60)["state"], "APPROVAL_EXPIRED")
        self.assertNotIn("confirmation_examples", self.read(60))
        self.assertIsNone(self.read(600))  # Existing unsubmitted technical refresh.
        self.assertEqual(self.read(3600)["state"], "REQUEST_EXPIRED")

    def test_superseded_or_revoked_proposals_are_not_confirmable(self):
        self.store.save_proposal(replace(self.package, proposal_id="another"))
        self.assertEqual(self.read()["state"], "SUPERSEDED")
        self.assertNotIn("confirmation_examples", self.read())
        self.store.revoke_proposal(self.package.digest, reason="withdrawn")
        for seconds in (0, 601):
            self.assertEqual(self.read(seconds)["state"], "REVOKED")
            self.assertNotIn("confirmation_examples", self.read(seconds))

    def test_cancelled_request_does_not_prompt_or_refresh(self):
        self.approve()
        cancel_purchase_request(self.path, self.store, reason="owner cancelled")
        result = self.read(600)
        self.assertEqual(result["state"], "CANCELLED_BY_OWNER")
        self.assertTrue(result["approval_already_recorded"])
        self.assertFalse(result["orders_created"])
        self.assertNotIn("confirmation_examples", result)

    def test_preflight_block_is_distinct_from_a_possible_submission(self):
        journal = self.executions.claim(self.package, self.approve(), now=NOW)
        journal["state"] = "BLOCKED_BEFORE_SUBMISSION"
        self.executions.save(journal)
        result = self.read()
        self.assertEqual(result["state"], "BLOCKED_BEFORE_SUBMISSION")
        self.assertFalse(result["orders_created"])
        self.assertNotIn("confirmation_examples", result)
        self.assertIsNone(self.read(601))
        journal["orders"][0]["state"] = "SUBMISSION_INTENT"
        self.executions.save(journal)
        self.assertTrue(self.read(601)["reconciliation_required"])
        journal["proposal_id"] = "different"
        self.executions.save(journal)
        with self.assertRaisesRegex(TradeProposalError, "invalid"):
            self.read(601)

    def test_corrupt_approval_never_reverts_to_pending(self):
        self.approve()
        path = self.store.approved / f"{self.package.digest}.json"
        stored = json.loads(path.read_text())
        self.store._atomic_json(path, {**stored, "proposal_id": "different"})
        with self.assertRaisesRegex(TradeProposalError, "does not match"):
            self.read()

    def test_possible_submission_survives_revocation_and_expiry_until_reconciled(self):
        journal = self.executions.claim(self.package, self.approve(), now=NOW)
        journal["state"] = "PREFLIGHT_PASSED"
        journal["orders"][0]["state"] = "SUBMISSION_INTENT"
        self.executions.save(journal)
        cancel_purchase_request(self.path, self.store, reason="owner cancelled")
        result = self.read(3601)
        self.assertEqual(result["state"], "RECONCILIATION_REQUIRED")
        self.assertTrue(result["reconciliation_required"])
        self.assertIsNone(result["orders_created"])
        self.assertNotIn("confirmation_examples", result)
        self.assertTrue(result["request_cancelled"])
        self.assertTrue(result["request_expired"])
        journal["state"] = "COMPLETE"
        journal["orders"][0].update(state="CANCELLED", executed_quantity=2, remained_quantity=3)
        self.executions.save(journal)
        result = self.read(3601)
        self.assertEqual(result["state"], "COMPLETE")
        self.assertTrue(result["orders_created"])
        self.assertFalse(result["reconciliation_required"])
        self.assertEqual(result["orders"][0]["state"], "CANCELLED")
        self.assertEqual(result["orders"][0]["executed_quantity"], 2)
        self.assertNotIn("confirmation_examples", result)

    def test_builder_never_prepares_or_resubmits_a_completed_purchase(self):
        journal = self.executions.claim(self.package, self.approve(), now=NOW)
        journal["state"] = "COMPLETE"
        journal["orders"][0].update(state="FILLED", executed_quantity=5, remained_quantity=0)
        self.executions.save(journal)
        bcs = Mock()
        result = build_requested_purchase(
            path=self.path,
            session=None,
            bcs=bcs,
            policy_file=POLICY_PATH,
            store=self.store,
        )
        self.assertEqual(result["state"], "COMPLETE")
        self.assertEqual(result["orders"][0]["state"], "FILLED")
        self.assertEqual(result["proposal_digest"], self.package.digest)
        self.assertNotIn("confirmation_examples", result)
        self.assertFalse(bcs.mock_calls)


class RequestedPurchaseTests(unittest.TestCase):
    def build(self, *, client=None, units=5, price="99.00", cash=None):
        policy, report, snapshot = basket_report_and_snapshot()
        return ExactTradeProposalBuilder(
            client=client or FakeBcsClient(),
            investment_policy=policy,
            proposal_policy=TradeProposalPolicy.from_toml(POLICY_PATH),
            now=lambda: NOW,
        ).build_manager_actions(
            report=report,
            snapshot=snapshot,
            access_token=object(),
            actions=((ISIN, Side.BUY),),
            available_cash_rub=cash,
            requested_buys=(RequestedBuy(ISIN, units, Decimal(price)),),
        )

    def test_exact_owner_quantity_and_limit_survive_different_market_price(self):
        proposal = self.build()
        self.assertEqual(proposal.orders[0].quantity_units, 5)
        self.assertEqual(proposal.orders[0].limit_price, Decimal("99.00"))
        self.assertEqual(proposal.orders[0].estimated_cash_rub, Decimal("5000.00"))

    def test_insufficient_cash_never_silently_reduces_quantity(self):
        with self.assertRaisesRegex(TradeProposalError, "insufficient"):
            self.build(cash=Decimal("2000"))

    def test_qualification_uncertainty_is_bound_into_exact_approved_order(self):
        client = FakeBcsClient()
        client.instrument = replace(client.instrument, available_for_unqualified=False)
        proposal = self.build(client=client)
        self.assertTrue(proposal.orders[0].broker_eligibility_check_required)
        with tempfile.TemporaryDirectory() as directory:
            store = LocalTradeGateStore(Path(directory))
            store.save_proposal(proposal)
            self.assertEqual(store.load_proposal(proposal.digest), proposal)
        client.instrument = replace(client.instrument, is_qualified_only=True)
        with self.assertRaisesRegex(TradeProposalError, "unqualified"):
            self.build(client=client)

    def test_unit_and_tick_mismatch_are_rejected_not_rounded(self):
        client = FakeBcsClient()
        client.instrument = replace(client.instrument, lot_size=10)
        with self.assertRaisesRegex(TradeProposalError, "whole number"):
            self.build(client=client)
        with self.assertRaisesRegex(TradeProposalError, "aligned"):
            self.build(price="99.001")

    def test_unchanged_current_book_is_valid_but_old_receipt_is_not(self):
        book = FakeBcsClient().fetch_order_book(object())
        book = replace(book, observed_at=NOW - timedelta(minutes=20), received_at=NOW)
        validate_market_observation(book, now=NOW, maximum_age_seconds=60)
        validate_market_observation(
            replace(book, observed_at=NOW + timedelta(milliseconds=200)),
            now=NOW,
            maximum_age_seconds=60,
        )
        for invalid in (
            replace(book, received_at=NOW - timedelta(seconds=61)),
            replace(book, observed_at=NOW - timedelta(days=1)),
            replace(book, observed_at=NOW + timedelta(minutes=1)),
        ):
            with self.assertRaises(ValueError):
                validate_market_observation(invalid, now=NOW, maximum_age_seconds=60)

    def test_confirmation_can_follow_unrelated_code_request(self):
        message = "Исправь код и упрости интерфейс.\n- делаешь закупку (даю свое подтверждение"
        self.assertIn("подтверждение", validate_semantic_confirmation(message))
        for suffix in ("\nНо покупки не выставляй", "\nПокупаем только половину", "\nЦена 101"):
            with self.assertRaises(ApprovalViolation):
                validate_semantic_confirmation(message + suffix)

    def test_purchase_confirmation_never_approves_sale(self):
        proposal = self.build()
        proposal = replace(proposal, orders=(replace(proposal.orders[0], side=Side.SELL),))
        with tempfile.TemporaryDirectory() as directory:
            store = LocalTradeGateStore(Path(directory))
            store.save_proposal(proposal)
            with self.assertRaisesRegex(ApprovalViolation, "side"):
                CodexConfirmationGate(
                    store=store, approval_ttl_seconds=600, now=lambda: NOW
                ).confirm_semantic(
                    proposal_digest=proposal.digest,
                    user_message="делаешь закупку (даю свое подтверждение",
                )

    def test_request_retry_reuses_digest_and_changed_economics_are_blocked(self):
        proposal = self.build()
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            path = root / "request.json"
            payload = {
                "request_id": str(uuid.uuid4()),
                "expires_at": (NOW + timedelta(hours=1)).isoformat(),
                "buys": [{"isin": ISIN, "units": 5, "limit_price": "99.00"}],
            }
            path.write_text(json.dumps(payload))
            request_id, digest, _, _ = read_purchase_request(path)
            store = LocalTradeGateStore(root / "state")
            store.save_proposal(proposal)
            store._atomic_json(
                store.root / "requests" / f"{request_id}.json",
                {
                    "request_digest": digest,
                    "proposal_digest": proposal.digest,
                },
            )
            self.assertEqual(prior_requested_proposal(path, store).digest, proposal.digest)
            payload["buys"][0]["units"] = 8
            path.write_text(json.dumps(payload))
            with self.assertRaisesRegex(TradeProposalError, "changed"):
                prior_requested_proposal(path, store)

    def test_cancelled_request_revokes_approval_but_keeps_reconciliation_evidence(self):
        proposal = self.build()
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            path = root / "request.json"
            path.write_text(
                json.dumps(
                    {
                        "request_id": str(uuid.uuid4()),
                        "expires_at": (NOW + timedelta(hours=1)).isoformat(),
                        "buys": [{"isin": ISIN, "units": 5, "limit_price": "99.00"}],
                    }
                )
            )
            request_id, digest, _, _ = read_purchase_request(path)
            store = LocalTradeGateStore(root / "state")
            store.save_proposal(proposal)
            store._atomic_json(
                store.root / "requests" / f"{request_id}.json",
                {
                    "request_digest": digest,
                    "proposal_digest": proposal.digest,
                },
            )
            gate = CodexConfirmationGate(store=store, approval_ttl_seconds=600, now=lambda: NOW)
            gate.confirm_semantic(
                proposal_digest=proposal.digest,
                user_message="Подтверждаю покупку предложенных бумаг",
            )
            result = cancel_purchase_request(path, store, reason="Owner will buy manually")
            self.assertEqual(result["state"], "CANCELLED_BY_OWNER")
            self.assertEqual(cancel_purchase_request(path, store, reason="Repeated"), result)
            with self.assertRaisesRegex(TradeProposalError, "cancelled"):
                prior_requested_proposal(path, store)
            with self.assertRaisesRegex(ApprovalViolation, "revoked"):
                store.load_approval(proposal.digest)
            with self.assertRaisesRegex(ApprovalViolation, "revoked"):
                gate.confirm_semantic(
                    proposal_digest=proposal.digest,
                    user_message="Подтверждаю покупку предложенных бумаг",
                )
            self.assertEqual(store.load_proposal(proposal.digest), proposal)

    def test_expired_technical_proposal_refreshes_only_without_possible_submission(self):
        proposal = self.build()  # The fixture quote/proposal is deliberately in the past.
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            path = root / "request.json"
            path.write_text(
                json.dumps(
                    {
                        "request_id": str(uuid.uuid4()),
                        "expires_at": (datetime.now(UTC) + timedelta(hours=1)).isoformat(),
                        "buys": [{"isin": ISIN, "units": 5, "limit_price": "99.00"}],
                    }
                )
            )
            request_id, digest, _, _ = read_purchase_request(path)
            store = LocalTradeGateStore(root / "state")
            store.save_proposal(proposal)
            store._atomic_json(
                store.root / "requests" / f"{request_id}.json",
                {
                    "request_digest": digest,
                    "proposal_digest": proposal.digest,
                },
            )
            self.assertIsNone(reusable_requested_proposal(path, store))
            journal = {
                "proposal_digest": proposal.digest,
                "state": "BLOCKED_BEFORE_SUBMISSION",
                "orders": [{"state": "PLANNED"}],
            }
            journal_path = store.root / "executions" / f"{proposal.digest}.json"
            store._atomic_json(journal_path, journal)
            self.assertIsNone(reusable_requested_proposal(path, store))
            for order_state in ("SUBMISSION_INTENT", "SUBMITTED", "FILLED", "CANCELLED"):
                journal["orders"][0]["state"] = order_state
                store._atomic_json(journal_path, journal)
                self.assertEqual(reusable_requested_proposal(path, store), proposal)
            journal["proposal_digest"] = "wrong"
            store._atomic_json(journal_path, journal)
            with self.assertRaisesRegex(TradeProposalError, "invalid"):
                reusable_requested_proposal(path, store)

    def test_closed_session_waits_without_market_wide_research_and_binds_request(self):
        client = FakeBcsClient()
        quotes = client.fetch_quotes
        client.fetch_quotes = lambda *args: tuple(
            replace(item, security_trading_status=18) for item in quotes(*args)
        )
        _, _, snapshot = basket_report_and_snapshot()
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            path = root / "request.json"
            request = {
                "request_id": str(uuid.uuid4()),
                "expires_at": (datetime.now(UTC) + timedelta(hours=1)).isoformat(),
                "buys": [{"isin": ISIN, "units": 5, "limit_price": "99.00"}],
            }
            path.write_text(json.dumps(request))
            store = LocalTradeGateStore(root / "state")
            with patch("invest_agent.requested_purchase.MoexIssClient") as moex:
                result = build_requested_purchase(
                    path=path,
                    session=SimpleNamespace(snapshot=snapshot, access_token=object()),
                    bcs=client,
                    policy_file=POLICY_PATH,
                    store=store,
                )
                moex.assert_not_called()
            self.assertEqual(result["state"], "WAITING_FOR_SESSION")
            self.assertFalse(result["orders_created"])
            request["buys"][0]["units"] = 8
            path.write_text(json.dumps(request))
            with self.assertRaisesRegex(TradeProposalError, "changed"):
                prior_requested_proposal(path, store)

    def test_selected_new_issue_uses_real_contract_types_and_preserves_exact_terms(self):
        from test_bond_report import bond, emitter
        from test_manager import rating

        from invest_agent.credit import RatingBand

        new_isin = "RU000A000004"
        _, report, snapshot = basket_report_and_snapshot()
        fake_moex = Mock()
        fake_moex.fetch_bond.return_value = bond(new_isin, 4)
        fake_moex.fetch_emitter.return_value = emitter(4, "Test issuer")
        candidate_credit = SimpleNamespace(
            passports=(
                rating(
                    new_isin,
                    emitter_id=4,
                    band=RatingBand.HIGHEST,
                ),
            ),
            failures=(),
        )
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            path = root / "request.json"
            path.write_text(
                json.dumps(
                    {
                        "request_id": str(uuid.uuid4()),
                        "expires_at": (datetime.now(UTC) + timedelta(hours=1)).isoformat(),
                        "buys": [{"isin": new_isin, "units": 5, "limit_price": "99.00"}],
                    }
                )
            )
            with (
                patch("invest_agent.requested_purchase.MoexIssClient", return_value=fake_moex),
                patch("invest_agent.requested_purchase.CbrRatingsClient"),
                patch("invest_agent.requested_purchase.BondPortfolioEnricher"),
                patch("invest_agent.requested_purchase.CreditPortfolioAnalyzer") as credit,
                patch("invest_agent.requested_purchase.PortfolioManager") as manager,
                patch(
                    "invest_agent.requested_purchase.ExactTradeProposalBuilder",
                    side_effect=lambda **kw: ExactTradeProposalBuilder(now=lambda: NOW, **kw),
                ),
            ):
                credit.return_value.analyze.side_effect = [Mock(), candidate_credit]
                manager.return_value.recommend.return_value = report
                result = build_requested_purchase(
                    path=path,
                    bcs=MultiFakeBcsClient(),
                    policy_file=POLICY_PATH,
                    store=LocalTradeGateStore(root / "state"),
                    session=SimpleNamespace(
                        snapshot=snapshot,
                        access_token=object(),
                        cash_by_settlement_term_rub=(("T1", snapshot.cash_rub),),
                    ),
                )
            self.assertEqual(result["orders"][0]["quantity_units"], 5)
            self.assertEqual(result["orders"][0]["limit_price"], "99.00")
            self.assertEqual(result["state"], "PENDING_EXPLICIT_CONFIRMATION")
            self.assertEqual(
                result["order_book_analysis"][0]["liquidity_state"],
                "NO_VISIBLE_LIQUIDITY_AT_LIMIT",
            )
            self.assertEqual(
                result["order_book_analysis"][0]["visible_unfilled_units"],
                5,
            )
            fake_moex.fetch_bond.assert_called_once_with(new_isin)

    def test_three_requested_buys_execute_once_through_confirmed_fake_broker(self):
        from test_executor import ExactPackageExecutorTests, FakeNormalizer, FakeReadClient

        from invest_agent.manager import ManagerPolicy

        buys = (
            RequestedBuy("RU000A000005", 5, Decimal("99.00")),
            RequestedBuy("RU000A000006", 10, Decimal("100.00")),
            RequestedBuy("RU000A000007", 15, Decimal("101.00")),
        )
        accrued = dict(
            zip(
                (x.isin for x in buys),
                map(Decimal, ("1", "2", "3")),
                strict=True,
            )
        )
        policy, report, snapshot = basket_report_and_snapshot()
        decisions = tuple(
            replace(x, market_value_rub=x.market_value_rub * 10) for x in report.decisions
        )
        snapshot = replace(
            snapshot,
            cash_rub=Decimal("40000.00"),
            positions=tuple(
                replace(p, quantity=p.quantity * 10, market_value_rub=p.market_value_rub * 10)
                for p in snapshot.positions
            ),
        )
        report = replace(
            report,
            snapshot_digest=snapshot.digest,
            decisions=decisions,
            bond_value_rub=Decimal("1000000"),
            managed_value_rub=snapshot.total_value_rub,
            total_value_rub=snapshot.total_value_rub,
            new_bond_candidates=tuple(
                replace(new_candidate(emitter_id=index + 10), ticker=buy.isin, isin=buy.isin)
                for index, buy in enumerate(buys)
            ),
        )
        client = MultiFakeBcsClient()
        original = client.fetch_instruments_by_isins
        client.fetch_instruments_by_isins = lambda token, isins: tuple(
            replace(
                x,
                accrued_interest=accrued[x.isin],
                available_for_unqualified=x.isin == buys[0].isin,
            )
            for x in original(token, isins)
        )
        package = ExactTradeProposalBuilder(
            client=client,
            investment_policy=policy,
            manager_policy=ManagerPolicy.from_toml(POLICY_PATH),
            proposal_policy=TradeProposalPolicy.from_toml(POLICY_PATH),
            now=lambda: NOW,
        ).build_manager_actions(
            report=report,
            snapshot=snapshot,
            access_token=object(),
            requested_buys=buys,
            actions=tuple((x.isin, Side.BUY) for x in buys),
        )
        self.assertEqual(
            sum((x.estimated_cash_rub for x in package.orders), Decimal("0")), Decimal("30170.00")
        )
        reader = FakeReadClient()
        reader.fetch_instruments_by_isins = client.fetch_instruments_by_isins
        with tempfile.TemporaryDirectory() as directory:
            executor, broker, _ = ExactPackageExecutorTests()._executor(
                directory,
                package,
                read_client=reader,
                normalizer=FakeNormalizer(snapshot),
            )
            result = executor.execute(package.digest)
            retry = executor.execute(package.digest)
            self.assertEqual(result.state, "COMPLETE")
            self.assertEqual(retry.state, "COMPLETE")
            self.assertEqual(broker.create_count, 3)
            self.assertEqual([x["executed_quantity"] for x in result.orders], [5, 10, 15])
            self.assertEqual(
                [x["limit_price"] for x in result.orders], ["99.00", "100.00", "101.00"]
            )


if __name__ == "__main__":
    unittest.main()
