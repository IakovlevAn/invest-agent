"""No live credentials or broker operations."""

import tempfile
import unittest
from dataclasses import replace
from decimal import Decimal as D

import test_bcs_read_client as catalog
import test_executor as fake
from test_trade_proposal import NOW, POLICY_PATH, basket_report_and_snapshot

from invest_agent.brokers.bcs import MTSS_ISIN, BcsApiError, BcsOrderBookLevel
from invest_agent.domain import Side
from invest_agent.executor import ExecutionViolation
from invest_agent.manager import ManagerPolicy
from invest_agent.mtss_reduction import MtssSettlementReader, valid_order
from invest_agent.trade_dialog import question_for
from invest_agent.trade_proposal import (
    ExactTradeProposalBuilder,
    TradeProposalError,
    TradeProposalPolicy,
)


def stock_record():
    return dict(
        catalog.catalog_record(MTSS_ISIN),
        ticker="MTSS",
        instrumentType="STOCK",
        lotSize=10,
        minimumStep=0.05,
        accruedInt=0,
        primaryBoard="TQBR",
        boards=[dict(classCode="TQBR", exchange="MOEX")],
    )


class Reader(fake.FakeReadClient):
    def __init__(self, snap):
        super().__init__()
        (self.instrument,) = catalog.LqdtCatalogTests.resolve([stock_record()], (MTSS_ISIN,))
        self.raw = {
            "positions": [
                dict(
                    term=term,
                    agreementId="test",
                    currency="RUB",
                    exchange="MOEX",
                    board=board,
                    ticker=ticker,
                    instrumentType=kind,
                    locked=0,
                    quantity=units,
                    currentPrice=value / units,
                    currentValueRub=value,
                    isBlockedTradeAccount=False,
                    isBlocked=False,
                )
                for term in ("T0", "T1", "T2")
                for board, ticker, kind, units, value in [
                    ("TQBR", "MTSS", "STOCK", 800, 128000),
                    ("", "RUB", "MONEY", 1, 20000),
                    *(
                        ("TQCB", x.ticker, "BOND", int(x.quantity), int(x.market_value_rub))
                        for x in snap.positions
                    ),
                ]
            ]
        }

    def fetch_raw_portfolio(self, access_token):
        return self.raw

    def fetch_instruments_by_isins(self, access_token, isins):
        return (self.instrument,)

    def fetch_quotes(self, access_token, instruments):
        (quote,) = super().fetch_quotes(access_token, instruments)
        return (replace(quote, bid=D("160.00"), offer=D("160.05"), received_at=NOW),)

    def fetch_order_book(self, access_token, *, ticker, class_code):
        book = super().fetch_order_book(access_token, ticker=ticker, class_code=class_code)
        return replace(
            book,
            received_at=NOW,
            bids=(BcsOrderBookLevel(D("160.00"), 500),),
            asks=(BcsOrderBookLevel(D("160.05"), 400),),
        )


class StockTests(unittest.TestCase):
    def setUp(self):
        policy, report, snap = basket_report_and_snapshot()
        self.market = Reader(snap)
        self.norm = MtssSettlementReader(now=lambda: NOW)
        self.snap = self.norm.normalize(self.market.raw, is_iis=True)
        first, second = report.decisions
        self.report = replace(
            report,
            decisions=(replace(first, emitter_id=1352), second),
            snapshot_digest=self.snap.digest,
            managed_value_rub=self.snap.total_value_rub,
        )
        self.builder = ExactTradeProposalBuilder(
            client=self.market,
            investment_policy=policy,
            manager_policy=ManagerPolicy.from_toml(POLICY_PATH),
            proposal_policy=TradeProposalPolicy.from_toml(POLICY_PATH),
            now=lambda: NOW,
        )

    def build(self, actions=((MTSS_ISIN, Side.SELL),)):
        return self.builder.build_manager_actions(
            snapshot=self.snap,
            report=self.report,
            access_token=object(),
            actions=actions,
        )

    def test_smal_is_not_a_standard_lot_or_a_fallback(self):
        main = stock_record()
        odd = dict(main, lotSize=1, boards=[dict(classCode="SMAL", exchange="MOEX")])
        resolve = catalog.LqdtCatalogTests.resolve
        for records in ([odd, main], [main, odd]):
            (item,) = resolve(records, (MTSS_ISIN,))
            self.assertTrue(item.is_mtss_moex)
            self.assertEqual(item.lot_size, 10)
        for records in ([odd], [main, dict(main, lotSize=1)], [dict(main, minimumStep=1)]):
            with self.assertRaises(BcsApiError):
                resolve(records, (MTSS_ISIN,))

    def test_no_buy_no_mixed_no_blocked(self):
        for actions in (
            ((MTSS_ISIN, Side.BUY),),
            ((MTSS_ISIN, Side.SELL), ("RU000A000003", Side.SELL)),
        ):
            with self.assertRaises(TradeProposalError):
                self.build(actions)
        self.market.instrument = replace(self.market.instrument, is_blocked=True)
        with self.assertRaises(TradeProposalError):
            self.build()

    def test_account_settlement_mismatch_or_locked_stock(self):
        for change in (
            dict(locked=1),
            dict(quantity=790),
            dict(isBlocked=True),
            dict(board="SMAL"),
            dict(agreementId="different"),
        ):
            row = self.market.raw["positions"][4]
            alt = self.market.raw["positions"].copy()
            alt[4] = dict(row, **change)
            with self.subTest(change=change), self.assertRaises(ValueError):
                self.norm.normalize({"positions": alt}, is_iis=True)

    def test_minimum_lots_and_no_replay(self):
        pkg = self.build()
        (order,) = pkg.orders
        self.assertTrue(valid_order(order))
        self.assertEqual(order.quantity_units, 560)
        self.assertEqual(order.estimated_cash_rub, D("89600"))
        self.assertIn("160,00 ₽ за акцию", question_for(pkg))
        with tempfile.TemporaryDirectory() as tmp:
            executor, broker, _ = fake.ExactPackageExecutorTests()._executor(
                tmp,
                pkg,
                read_client=self.market,
                normalizer=self.norm,
            )
            self.assertEqual(executor.execute(pkg.digest).state, "COMPLETE")
            self.assertEqual(executor.execute(pkg.digest).state, "COMPLETE")
            self.assertEqual(broker.create_count, 1)

    def test_changed_holding_blocks_before_submission(self):
        pkg = self.build()
        self.market.raw["positions"][4]["quantity"] = 250
        with tempfile.TemporaryDirectory() as tmp:
            executor, broker, calls = fake.ExactPackageExecutorTests()._executor(
                tmp,
                pkg,
                read_client=self.market,
                normalizer=self.norm,
            )
            with self.assertRaises(ExecutionViolation):
                executor.execute(pkg.digest)
            self.assertEqual(broker.create_count, 0)
            self.assertNotIn("trade-exchange", calls)
