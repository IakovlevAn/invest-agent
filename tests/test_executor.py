from __future__ import annotations

import tempfile
import unittest
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from pathlib import Path

from invest_agent.approval import ApprovalViolation
from invest_agent.brokers.bcs import (
    BcsAccessToken,
    BcsApiError,
    BcsBoard,
    BcsInstrument,
    BcsOrderBook,
    BcsOrderBookLevel,
    BcsQuote,
    BcsTokenPair,
)
from invest_agent.brokers.bcs_trade import (
    BcsOperationAck,
    BcsOrderNotFound,
    BcsOrderState,
)
from invest_agent.domain import (
    InstrumentType,
    OrderIntent,
    OrderType,
    PortfolioSnapshot,
    ProposalBundle,
    Side,
    holdings_digest,
)
from invest_agent.executor import (
    ExactPackageExecutor,
    ExecutionViolation,
    LocalExecutionStore,
)
from invest_agent.policy import InvestmentPolicy
from invest_agent.trade_proposal import (
    CodexConfirmationGate,
    LocalTradeGateStore,
    TradeProposalError,
    TradeProposalPolicy,
)

NOW = datetime(2026, 8, 8, 12, 0, tzinfo=UTC)
ISIN = "RU000A000001"
SECOND_ISIN = "RU000A000002"
POLICY_PATH = Path(__file__).parents[1] / "config" / "investment_policy.toml"


class FakeTokenStore:
    def __init__(self, token: str, events: list[str]) -> None:
        self.token = token
        self.events = events

    def get(self) -> str:
        self.events.append("token-get")
        return self.token

    def set(self, token: str) -> None:
        self.token = token
        self.events.append("token-set")


class FakeNormalizer:
    def __init__(self, snapshot: PortfolioSnapshot) -> None:
        self.snapshot = snapshot

    def normalize(self, raw, *, is_iis: bool) -> PortfolioSnapshot:
        return self.snapshot

    def cash_by_settlement_term(self, raw) -> dict[str, Decimal]:
        return {"T0": self.snapshot.cash_rub, "T1": self.snapshot.cash_rub}


class AlternatingNormalizer(FakeNormalizer):
    def __init__(self, first: PortfolioSnapshot, second: PortfolioSnapshot) -> None:
        super().__init__(first)
        self.second = second
        self.calls = 0

    def normalize(self, raw, *, is_iis: bool) -> PortfolioSnapshot:
        self.calls += 1
        return self.snapshot if self.calls == 1 else self.second


class FakeReadClient:
    def __init__(self, *, shallow_book: bool = False) -> None:
        self.shallow_book = shallow_book

    def exchange_read_only_refresh_token(self, refresh_token: str) -> BcsTokenPair:
        return token_pair("read")

    def fetch_raw_portfolio(self, access_token: BcsAccessToken):
        return {"unused": True}

    def fetch_instruments_by_isins(self, access_token, isins):
        return tuple(instrument(isin) for isin in isins)

    def fetch_quotes(self, access_token, instruments):
        return tuple(
            BcsQuote(
                ticker=ticker,
                class_code=class_code,
                observed_at=NOW - timedelta(seconds=1),
                security_trading_status=17,
                currency="RUB",
                bid=Decimal("99.90"),
                offer=Decimal("100.10"),
                last=Decimal("100"),
                bid_yield=Decimal("20"),
                offer_yield=Decimal("20"),
            )
            for ticker, class_code in instruments
        )

    def fetch_order_book(self, access_token, *, ticker, class_code):
        quantity = 1 if self.shallow_book else 100
        return BcsOrderBook(
            ticker=ticker,
            class_code=class_code,
            observed_at=NOW - timedelta(seconds=1),
            bids=(BcsOrderBookLevel(Decimal("99.90"), 100),),
            asks=(BcsOrderBookLevel(Decimal("100.10"), quantity),),
        )


class FakeTradeClient:
    def __init__(
        self,
        events: list[str],
        *,
        active: bool = False,
        fail_on_create_number: int | None = None,
    ) -> None:
        self.events = events
        self.active = active
        self.fail_on_create_number = fail_on_create_number
        self.created: dict[str, OrderIntent] = {}
        self.create_count = 0
        self.cancelled: list[str] = []

    def exchange_trade_refresh_token(self, refresh_token: str) -> BcsTokenPair:
        self.events.append("trade-exchange")
        return token_pair("trade")

    def get_order_status(self, access_token, *, client_order_id: str):
        order = self.created.get(client_order_id)
        if order is None:
            raise BcsOrderNotFound("order-status", 404)
        status = "1" if self.active else "2"
        executed = 0 if self.active else order.quantity_units
        remained = order.quantity_units if self.active else 0
        return BcsOrderState(
            client_order_id=client_order_id,
            order_status=status,
            execution_type="12",
            order_quantity=order.quantity_units,
            executed_quantity=executed,
            remained_quantity=remained,
            ticker=order.ticker,
            class_code=order.class_code,
            side="1" if order.side is Side.BUY else "2",
            order_type="2",
            price=order.limit_price or Decimal("0"),
            currency="RUB",
            order_id=f"broker-{client_order_id}",
            transaction_time=NOW,
            reject_reason=None,
        )

    def create_limit_order(self, access_token, *, order, client_order_id):
        self.events.append("create")
        if "token-set" not in self.events[self.events.index("trade-exchange") + 1 :]:
            raise AssertionError("rotated trade token was not stored before the order")
        self.create_count += 1
        if self.create_count == self.fail_on_create_number:
            raise RuntimeError("simulated broker failure")
        self.created[client_order_id] = order
        return BcsOperationAck(client_order_id, "OK")

    def cancel_order(self, access_token, *, order_client_id, cancel_client_id):
        self.events.append("cancel")
        self.cancelled.append(order_client_id)
        return BcsOperationAck(cancel_client_id, "OK")


def token_pair(label: str) -> BcsTokenPair:
    return BcsTokenPair(
        access_token=BcsAccessToken(f"{label}-access", NOW + timedelta(hours=2)),
        refresh_token=f"{label}-rotated-refresh",
        refresh_expires_at=NOW + timedelta(days=1),
    )


def instrument(isin: str) -> BcsInstrument:
    return BcsInstrument(
        ticker=isin,
        isin=isin,
        display_name="Тестовая облигация",
        instrument_type="BONDS",
        boards=(BcsBoard("TQCB", "MOEX"),),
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


def order(isin: str = ISIN, *, valid_seconds: int = 3600) -> OrderIntent:
    return OrderIntent(
        instrument_uid=f"BCS:TQCB:{isin}",
        ticker=isin,
        class_code="TQCB",
        instrument_type=InstrumentType.BOND,
        side=Side.BUY,
        order_type=OrderType.LIMIT,
        lots=5,
        limit_price=Decimal("100.10"),
        currency="RUB",
        lot_size=1,
        price_step=Decimal("0.01"),
        estimated_cash_rub=Decimal("5055"),
        quote_observed_at=NOW - timedelta(seconds=2),
        order_valid_until=NOW + timedelta(seconds=valid_seconds),
    )


def proposal(*orders: OrderIntent, ttl_seconds: int = 600) -> ProposalBundle:
    return ProposalBundle(
        proposal_id="proposal-test",
        portfolio_snapshot_digest="snapshot-test",
        account_ref=snapshot().account_ref,
        holdings_digest=holdings_digest(snapshot()),
        created_at=NOW,
        expires_at=NOW + timedelta(seconds=ttl_seconds),
        orders=orders or (order(),),
        rationale=("test",),
        projected_annual_return=Decimal("0.20"),
        projected_stress_loss=Decimal("0.05"),
    )


def snapshot() -> PortfolioSnapshot:
    return PortfolioSnapshot(
        account_ref="bcs:test",
        is_iis=True,
        as_of=NOW,
        cash_rub=Decimal("50000"),
        positions=(),
    )


class MutableClock:
    def __init__(self) -> None:
        self.value = NOW

    def now(self) -> datetime:
        return self.value

    def sleep(self, seconds: float) -> None:
        self.value += timedelta(seconds=seconds)


class ExactPackageExecutorTests(unittest.TestCase):
    def _executor(
        self,
        directory: str,
        package: ProposalBundle,
        *,
        approve: bool = True,
        read_client: FakeReadClient | None = None,
        trade_client: FakeTradeClient | None = None,
        clock: MutableClock | None = None,
        normalizer: FakeNormalizer | None = None,
    ):
        root = Path(directory)
        gate_store = LocalTradeGateStore(root / "gate")
        gate_store.save_proposal(package)
        if approve:
            CodexConfirmationGate(
                store=gate_store,
                approval_ttl_seconds=600,
                now=(clock.now if clock else lambda: NOW),
            ).confirm_semantic(
                proposal_digest=package.digest,
                user_message=("Подтверждаю выставление всех предложенных заявок"),
            )
        events: list[str] = []
        trade = trade_client or FakeTradeClient(events)
        if trade_client is not None:
            events = trade_client.events
        effective_clock = clock or MutableClock()
        executor = ExactPackageExecutor(
            gate_store=gate_store,
            execution_store=LocalExecutionStore(root / "executions"),
            read_client=read_client or FakeReadClient(),
            trade_client=trade,
            read_token_store=FakeTokenStore("read-refresh", events),
            trade_token_store=FakeTokenStore("trade-refresh", events),
            normalizer=normalizer or FakeNormalizer(snapshot()),
            investment_policy=InvestmentPolicy.from_toml(POLICY_PATH),
            proposal_policy=TradeProposalPolicy.from_toml(POLICY_PATH),
            now=effective_clock.now,
            sleep=effective_clock.sleep,
            poll_seconds=2,
        )
        return executor, trade, events

    def test_exact_approval_submits_once_and_retry_does_not_duplicate(self) -> None:
        package = proposal(order())
        with tempfile.TemporaryDirectory() as directory:
            executor, trade, events = self._executor(directory, package)

            first = executor.execute(package.digest)
            second = executor.execute(package.digest)

        self.assertEqual(first.state, "COMPLETE")
        self.assertEqual(second.state, "COMPLETE")
        self.assertEqual(trade.create_count, 1)
        self.assertLess(events.index("trade-exchange"), events.index("create"))

    def test_transient_status_error_keeps_resting_order_instead_of_cancelling(self) -> None:
        package = proposal(order())
        events: list[str] = []
        trade = FakeTradeClient(events)
        original = trade.get_order_status
        failed_once = False

        def flaky_status(*args, **kwargs):
            nonlocal failed_once
            client_order_id = kwargs["client_order_id"]
            if client_order_id in trade.created and not failed_once:
                failed_once = True
                raise BcsApiError("order-status-network", 0)
            return original(*args, **kwargs)

        trade.get_order_status = flaky_status
        with tempfile.TemporaryDirectory() as directory:
            executor, _, _ = self._executor(
                directory,
                package,
                trade_client=trade,
            )
            report = executor.execute(package.digest)

        self.assertTrue(failed_once)
        self.assertEqual(report.state, "COMPLETE")
        self.assertEqual(report.orders[0]["state"], "FILLED")
        self.assertEqual(trade.cancelled, [])

    def test_absent_approval_blocks_before_trade_authorization(self) -> None:
        package = proposal(order())
        with tempfile.TemporaryDirectory() as directory:
            executor, trade, events = self._executor(directory, package, approve=False)

            with self.assertRaises(TradeProposalError):
                executor.execute(package.digest)

        self.assertEqual(trade.create_count, 0)
        self.assertNotIn("trade-exchange", events)

    def test_revoked_purchase_cannot_load_tokens_or_submit(self):
        package = proposal(order())
        with tempfile.TemporaryDirectory() as directory:
            executor, trade, events = self._executor(directory, package)
            executor._gate_store.revoke_proposal(package.digest, reason="Owner cancelled")
            with self.assertRaisesRegex(ApprovalViolation, "revoked"):
                executor.execute(package.digest)
        self.assertEqual(trade.create_count, 0)
        self.assertNotIn("trade-exchange", events)
        self.assertNotIn("token-set", events)

    def test_slow_status_lookup_cannot_send_after_confirmation_expiry(self):
        clock = MutableClock()
        events = []
        trade = FakeTradeClient(events)
        original = trade.get_order_status

        def delayed_status(*args, **kwargs):
            clock.sleep(601)
            return original(*args, **kwargs)

        trade.get_order_status = delayed_status
        package = proposal(order())
        with tempfile.TemporaryDirectory() as directory:
            executor, _, _ = self._executor(directory, package, clock=clock, trade_client=trade)
            with self.assertRaises(ExecutionViolation):
                executor.execute(package.digest)
            report = executor._execution_store.report(package.digest)
        self.assertEqual(trade.create_count, 0)
        self.assertEqual(report.state, "BLOCKED_BEFORE_SUBMISSION")
        self.assertIn("expired", report.as_dict()["error"])

    def test_owner_selected_catalogue_uncertainty_reaches_broker_only_when_approved(self):
        for broker_check in (False, True):
            with (
                self.subTest(broker_check=broker_check),
                tempfile.TemporaryDirectory() as directory,
            ):
                client = FakeReadClient()
                client.fetch_instruments_by_isins = lambda token, isins: tuple(
                    replace(instrument(isin), available_for_unqualified=False) for isin in isins
                )
                package = proposal(
                    replace(
                        order(),
                        broker_eligibility_check_required=broker_check,
                    )
                )
                executor, trade, events = self._executor(directory, package, read_client=client)
                if broker_check:
                    result = executor.execute(package.digest)
                    self.assertEqual(result.state, "COMPLETE")
                    self.assertEqual(trade.create_count, 1)
                else:
                    with self.assertRaisesRegex(ExecutionViolation, "not available"):
                        executor.execute(package.digest)
                    self.assertEqual(trade.create_count, 0)
                    self.assertNotIn("trade-exchange", events)

    def test_live_receipt_accepts_unchanged_same_day_market_events(self):
        client = FakeReadClient()
        fetch_quotes, fetch_book = client.fetch_quotes, client.fetch_order_book
        client.fetch_quotes = lambda *args: tuple(
            replace(q, observed_at=NOW - timedelta(minutes=20), received_at=NOW)
            for q in fetch_quotes(*args)
        )
        client.fetch_order_book = lambda *args, **kwargs: replace(
            fetch_book(*args, **kwargs),
            observed_at=NOW - timedelta(minutes=20),
            received_at=NOW,
        )
        with tempfile.TemporaryDirectory() as directory:
            package = proposal(order())
            executor, trade, _ = self._executor(directory, package, read_client=client)
            result = executor.execute(package.digest)
            self.assertEqual(result.state, "COMPLETE")
            self.assertEqual(trade.create_count, 1)

    def test_resting_limit_submits_even_when_displayed_depth_is_shallow(self) -> None:
        package = proposal(order())
        with tempfile.TemporaryDirectory() as directory:
            executor, trade, events = self._executor(
                directory,
                package,
                read_client=FakeReadClient(shallow_book=True),
            )

            report = executor.execute(package.digest)

        self.assertEqual(report.state, "COMPLETE")
        self.assertEqual(trade.create_count, 1)
        self.assertIn("trade-exchange", events)

    def test_stale_quote_or_book_blocks_before_trade_authorization_for_resting_limit(
        self,
    ) -> None:
        for stale_source in ("quote", "book"):
            for age_seconds in (61, -6):
                with self.subTest(stale_source=stale_source, age_seconds=age_seconds):
                    client = FakeReadClient()
                    stale_at = NOW - timedelta(seconds=age_seconds)
                    if stale_source == "quote":
                        quotes = client.fetch_quotes(None, ((ISIN, "TQCB"),))
                        client.fetch_quotes = lambda *args, quotes=quotes, at=stale_at: tuple(
                            replace(quote, observed_at=at) for quote in quotes
                        )
                    else:
                        book = client.fetch_order_book(None, ticker=ISIN, class_code="TQCB")
                        client.fetch_order_book = lambda *args, book=book, at=stale_at, **kw: (
                            replace(book, observed_at=at)
                        )
                    package = proposal(order())
                    with tempfile.TemporaryDirectory() as directory:
                        executor, trade, events = self._executor(
                            directory, package, read_client=client
                        )

                        with self.assertRaisesRegex(ExecutionViolation, "stale"):
                            executor.execute(package.digest)

                    self.assertEqual(trade.create_count, 0)
                    self.assertNotIn("trade-exchange", events)

    def test_fresh_resting_limit_submits_when_book_has_no_depth(self) -> None:
        client = FakeReadClient()
        book = client.fetch_order_book(None, ticker=ISIN, class_code="TQCB")
        client.fetch_order_book = lambda *args, **kwargs: replace(book, bids=(), asks=())
        package = proposal(order())
        with tempfile.TemporaryDirectory() as directory:
            executor, trade, _ = self._executor(directory, package, read_client=client)

            report = executor.execute(package.digest)

        self.assertEqual(report.state, "COMPLETE")
        self.assertEqual(trade.create_count, 1)

    def test_slow_book_fetch_cannot_hide_newly_stale_market_data(self) -> None:
        clock = MutableClock()
        client = FakeReadClient()
        original = client.fetch_order_book

        def delayed_book(access_token, **kwargs):
            clock.sleep(61)
            return original(access_token, **kwargs)

        client.fetch_order_book = delayed_book
        package = proposal(order())
        with tempfile.TemporaryDirectory() as directory:
            executor, trade, events = self._executor(
                directory, package, read_client=client, clock=clock
            )

            with self.assertRaisesRegex(ExecutionViolation, "stale"):
                executor.execute(package.digest)

        self.assertEqual(trade.create_count, 0)
        self.assertNotIn("trade-exchange", events)

    def test_different_trade_token_account_blocks_before_order(self) -> None:
        package = proposal(order())
        other_account = replace(snapshot(), account_ref="bcs:other")
        with tempfile.TemporaryDirectory() as directory:
            executor, trade, events = self._executor(
                directory,
                package,
                normalizer=AlternatingNormalizer(snapshot(), other_account),
            )

            with self.assertRaisesRegex(ExecutionViolation, "different BCS accounts"):
                executor.execute(package.digest)

        self.assertEqual(trade.create_count, 0)
        self.assertIn("trade-exchange", events)

    def test_account_risk_inputs_and_legacy_packages_block_before_trade(self):
        for package, current in (
            (proposal(), replace(snapshot(), account_ref="bcs:different")),
            (proposal(), replace(snapshot(), cash_rub=Decimal("48000"))),
            (replace(proposal(), account_ref=None, holdings_digest=None), snapshot()),
        ):
            with tempfile.TemporaryDirectory() as directory:
                executor, trade, events = self._executor(
                    directory,
                    package,
                    normalizer=FakeNormalizer(current),
                )
                with self.assertRaises(ExecutionViolation):
                    executor.execute(package.digest)
                self.assertEqual(trade.create_count, 0)
                self.assertNotIn("trade-exchange", events)

    def test_ambiguous_prior_submission_never_reenters_create(self):
        package = proposal()
        with tempfile.TemporaryDirectory() as directory:
            executor, trade, events = self._executor(directory, package)
            store = executor._execution_store
            journal = store.claim(
                package, executor._gate_store.load_approval(package.digest), now=NOW
            )
            journal["state"] = "PREFLIGHT_PASSED"
            journal["orders"][0]["state"] = "SUBMISSION_INTENT"
            store.save(journal)
            with self.assertRaisesRegex(ExecutionViolation, "reconcile"):
                executor.execute(package.digest)
            self.assertEqual(executor.reconcile(package.digest).state, "NEEDS_ATTENTION")
            with self.assertRaisesRegex(ExecutionViolation, "reconcile"):
                executor.execute(package.digest)
            self.assertEqual(trade.create_count, 0)

    def test_concurrent_execution_cannot_refresh_or_submit(self):
        from invest_agent.local_state import state_lock

        package = proposal()
        with tempfile.TemporaryDirectory() as directory:
            executor, trade, events = self._executor(directory, package)
            with (
                state_lock(executor._execution_store.root / ".executor.lock"),
                self.assertRaises(TimeoutError),
            ):
                executor.execute(package.digest)
            self.assertEqual(events, [])
            self.assertEqual(trade.create_count, 0)

    def test_t1_must_cover_fee_buffer(self):
        package = proposal()
        normalizer = FakeNormalizer(snapshot())
        normalizer.cash_by_settlement_term = lambda raw: {"T1": Decimal("5055")}
        with tempfile.TemporaryDirectory() as directory:
            executor, trade, _ = self._executor(directory, package, normalizer=normalizer)
            with self.assertRaisesRegex(ExecutionViolation, "cash"):
                executor.execute(package.digest)
            self.assertEqual(trade.create_count, 0)

    def test_comparison_uses_reference_quote_not_owner_limit(self):
        package = proposal(replace(order(), reference_price=Decimal("98")))
        with tempfile.TemporaryDirectory() as directory:
            executor, trade, _ = self._executor(directory, package)
            with self.assertRaisesRegex(ExecutionViolation, "price drift"):
                executor.execute(package.digest)
            self.assertEqual(trade.create_count, 0)

    def test_later_submission_failure_requests_cancel_for_earlier_order(self) -> None:
        events: list[str] = []
        trade = FakeTradeClient(events, active=True, fail_on_create_number=2)
        package = proposal(order(), order(SECOND_ISIN))
        with tempfile.TemporaryDirectory() as directory:
            executor, _, _ = self._executor(
                directory,
                package,
                trade_client=trade,
            )

            with self.assertRaisesRegex(ExecutionViolation, "broker execution failed"):
                executor.execute(package.digest)

        self.assertEqual(trade.create_count, 2)
        self.assertEqual(len(trade.cancelled), 1)

    def test_deadline_requests_cancel_for_active_order(self) -> None:
        clock = MutableClock()
        events: list[str] = []
        trade = FakeTradeClient(events, active=True)
        package = proposal(order(valid_seconds=3), ttl_seconds=2)
        with tempfile.TemporaryDirectory() as directory:
            executor, _, _ = self._executor(
                directory,
                package,
                trade_client=trade,
                clock=clock,
            )

            report = executor.execute(package.digest)

        self.assertEqual(report.state, "CANCEL_REQUESTED")
        self.assertEqual(len(trade.cancelled), 1)

    def test_reconcile_after_approval_expiry_never_creates_and_cancels_overdue(self) -> None:
        clock = MutableClock()
        events: list[str] = []
        trade = FakeTradeClient(events, active=True)
        package = proposal(order(valid_seconds=3600))
        with tempfile.TemporaryDirectory() as directory:
            executor, _, _ = self._executor(
                directory,
                package,
                trade_client=trade,
                clock=clock,
            )
            gate = executor._gate_store
            journal = executor._execution_store.claim(
                package,
                gate.load_approval(package.digest),
                now=NOW,
            )
            record = journal["orders"][0]
            record["state"] = "SUBMITTED"
            trade.created[str(record["client_order_id"])] = package.orders[0]
            executor._execution_store.save(journal)
            clock.value = NOW + timedelta(hours=2)

            report = executor.reconcile(package.digest)

        self.assertEqual(report.state, "CANCEL_REQUESTED")
        self.assertEqual(trade.create_count, 0)
        self.assertEqual(len(trade.cancelled), 1)


if __name__ == "__main__":
    unittest.main()
