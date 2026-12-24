"""Contract tests with in-memory market data and an isolated fake broker only."""

import json
import tempfile
import unittest
import uuid
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from decimal import Decimal as D
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import test_executor as fake
from test_trade_proposal import NOW, POLICY_PATH, basket_report_and_snapshot

from invest_agent.approval import ApprovalViolation
from invest_agent.brokers.bcs import LQDT_ISIN, BcsBoard, BcsOrderBookLevel
from invest_agent.domain import InstrumentType, Side
from invest_agent.executor import ExecutionViolation
from invest_agent.liquidity_fund import affordable_units
from invest_agent.manager import ManagerPolicy
from invest_agent.policy import PolicyViolation
from invest_agent.requested_purchase import build_requested_purchase
from invest_agent.trade_proposal import (
    ExactTradeProposalBuilder,
    LocalTradeGateStore,
    RequestedBuy,
    TradeProposalError,
    TradeProposalPolicy,
)

CASH = D("12073.50")
LIMIT = D("2.0100")


class FundReader(fake.FakeReadClient):
    def __init__(self):
        super().__init__()
        self.instrument = replace(
            fake.instrument(LQDT_ISIN),
            ticker="LQDT",
            instrument_type="ETF",
            primary_board="TQBR",
            boards=(BcsBoard("TQBR", "MOEX"),),
            face_value=D(0),
            accrued_interest=D(0),
            minimum_step=D("0.0001"),
            scale=4,
        )
        self.received = NOW
        self.ask = LIMIT

    def fetch_instruments_by_isins(self, access_token, isins):
        return (self.instrument,)

    def fetch_quotes(self, access_token, instruments):
        (item,) = super().fetch_quotes(access_token, instruments)
        return (
            replace(
                item,
                bid=self.ask - D("0.0001"),
                offer=self.ask,
                last=self.ask,
                received_at=self.received,
                bid_yield=None,
                offer_yield=None,
            ),
        )

    def fetch_order_book(self, access_token, *, ticker, class_code, depth=1):
        original = super().fetch_order_book(access_token, ticker=ticker, class_code=class_code)
        return replace(
            original,
            received_at=self.received,
            bids=(BcsOrderBookLevel(self.ask - D("0.0001"), 10000),),
            asks=(BcsOrderBookLevel(self.ask, 10000),),
        )


class LqdtTests(unittest.TestCase):
    def setUp(self):
        self.market = FundReader()
        self.policy, report, snap = basket_report_and_snapshot()
        self.snap = replace(snap, cash_rub=CASH)
        self.report = replace(
            report, snapshot_digest=self.snap.digest, managed_value_rub=self.snap.total_value_rub
        )

    def build(self, *, units=6000, limit=LIMIT):
        builder = ExactTradeProposalBuilder(
            client=self.market,
            investment_policy=self.policy,
            manager_policy=ManagerPolicy.from_toml(POLICY_PATH),
            proposal_policy=TradeProposalPolicy.from_toml(POLICY_PATH),
            now=lambda: NOW,
        )
        return builder.build_manager_actions(
            report=self.report,
            snapshot=self.snap,
            access_token=object(),
            actions=((LQDT_ISIN, Side.BUY),),
            requested_buys=(RequestedBuy(LQDT_ISIN, units, limit),),
        )

    def test_exact_ruble_cost_and_preserved_credit_inputs(self):
        self.assertEqual(affordable_units(CASH, LIMIT), 6000)
        proposal = self.build()
        (item,) = proposal.orders
        self.assertEqual(item.instrument_type, InstrumentType.FUND)
        self.assertEqual(item.estimated_cash_rub, D("12060.0000"))
        self.assertEqual(item.instrument_uid, "BCS:TQBR:RU000A1014L8")
        self.assertEqual(len(proposal.risk_inputs), 2)
        self.assertGreater(proposal.projected_stress_loss, D("0.12"))
        self.assertLess(proposal.projected_stress_loss, D("0.15"))
        for kwargs in (dict(units=6001), dict(limit=D("2.01001")), dict(limit=D("99"), units=1)):
            with self.subTest(kwargs=kwargs), self.assertRaises(TradeProposalError):
                self.build(**kwargs)

    def test_real_request_builder_skips_bond_lookup_for_fund(self):
        with (
            tempfile.TemporaryDirectory() as temp,
            patch("invest_agent.requested_purchase.MoexIssClient") as moex,
            patch("invest_agent.requested_purchase.CbrRatingsClient"),
            patch("invest_agent.requested_purchase.BondPortfolioEnricher"),
            patch("invest_agent.requested_purchase.CreditPortfolioAnalyzer"),
            patch("invest_agent.requested_purchase.PortfolioManager") as manager,
            patch(
                "invest_agent.requested_purchase.ExactTradeProposalBuilder",
                side_effect=lambda **kw: ExactTradeProposalBuilder(now=lambda: NOW, **kw),
            ),
        ):
            manager.return_value.recommend.return_value = self.report
            path = Path(temp) / "request.json"
            path.write_text(
                json.dumps(
                    {
                        "request_id": str(uuid.uuid4()),
                        "expires_at": (datetime.now(UTC) + timedelta(minutes=10)).isoformat(),
                        "buys": [{"isin": LQDT_ISIN, "units": 6000, "limit_price": str(LIMIT)}],
                    }
                )
            )
            result = build_requested_purchase(
                path=path,
                bcs=self.market,
                policy_file=POLICY_PATH,
                store=LocalTradeGateStore(Path(temp) / "gate"),
                session=SimpleNamespace(
                    snapshot=self.snap,
                    access_token=object(),
                    cash_by_settlement_term_rub=(("T0", D("3000.00")), ("T1", CASH)),
                ),
            )
            moex.return_value.fetch_bond.assert_not_called()
            self.assertFalse(result["orders_created"])
            self.assertEqual(D(result["remaining_after_fee_reserve_rub"]), D("1.44"))
            self.assertIn("2,0100", result["review_markdown"])
            self.assertNotIn("НКД", result["review_markdown"])

    def test_contract_and_protection(self):
        original = self.market.instrument
        for change in (
            dict(primary_board="SPBRU"),
            dict(is_blocked=True),
            dict(is_qualified_only=True),
            dict(available_for_unqualified=False),
            dict(settlement_currency="USD"),
            dict(instrument_type="BONDS"),
            dict(ticker="OTHER"),
            dict(lot_size=2),
            dict(accrued_interest=D(1)),
        ):
            self.market.instrument = replace(original, **change)
            with self.subTest(change=change), self.assertRaises(TradeProposalError):
                self.build()

    def test_stale_data_and_policy_are_enforced(self):
        self.market.received = NOW - timedelta(seconds=65)
        with self.assertRaises(TradeProposalError):
            self.build()
        self.market.received = NOW
        self.policy = replace(self.policy, maximum_drawdown=D("0.1"))
        with self.assertRaises(PolicyViolation):
            self.build()

    def test_executor_checks_and_idempotency(self):
        pkg = self.build()
        with tempfile.TemporaryDirectory() as tmp:
            execute, broker, _ = fake.ExactPackageExecutorTests()._executor(
                tmp,
                pkg,
                read_client=self.market,
                normalizer=fake.FakeNormalizer(self.snap),
            )
            self.assertEqual(execute.execute(pkg.digest).state, "COMPLETE")
            self.assertEqual(execute.execute(pkg.digest).state, "COMPLETE")
            self.assertEqual(broker.create_count, 1)
            (order,) = broker.created.values()
            self.assertEqual(order.limit_price, LIMIT)
            self.assertEqual(order.quantity_units, 6000)
            self.assertEqual(order.class_code, "TQBR")

    def test_no_submission_without_receipt_or_after_contract_change(self):
        pkg = self.build()
        for approve in (False, True):
            with self.subTest(approve=approve), tempfile.TemporaryDirectory() as tmp:
                reader = FundReader()
                if approve:
                    reader.instrument = replace(reader.instrument, is_blocked=True)
                executor, broker, calls = fake.ExactPackageExecutorTests()._executor(
                    tmp,
                    pkg,
                    read_client=reader,
                    normalizer=fake.FakeNormalizer(self.snap),
                    approve=approve,
                )
                with self.assertRaises((ApprovalViolation, TradeProposalError, ExecutionViolation)):
                    executor.execute(pkg.digest)
                self.assertEqual(broker.create_count, 0)
                self.assertNotIn("trade-exchange", calls)
