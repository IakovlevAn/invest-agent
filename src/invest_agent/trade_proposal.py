"""Exact, persisted and approval-gated trade packages for the Codex interface."""

from __future__ import annotations

import hashlib
import json
import os
import re
import tempfile
import tomllib
import unicodedata
import uuid
from collections.abc import Callable, Mapping
from dataclasses import dataclass, replace
from datetime import UTC, datetime, timedelta
from decimal import ROUND_CEILING, ROUND_FLOOR, Decimal
from pathlib import Path
from typing import Any

from invest_agent.approval import ApprovalViolation, validate_approval
from invest_agent.brokers.bcs import (
    LQDT_ISIN,
    MTSS_ISIN,
    BcsAccessToken,
    BcsInstrument,
    BcsOrderBook,
    BcsQuote,
    BcsReadClient,
)
from invest_agent.domain import (
    Approval,
    InstrumentType,
    OrderIntent,
    OrderType,
    PortfolioSnapshot,
    ProposalBundle,
    Side,
    holdings_digest,
)
from invest_agent.liquidity_fund import (
    FEE_RESERVE,
    affordable_units,
    fund_exposure,
    lqdt_contract,
    lqdt_market,
)
from invest_agent.manager import ManagerAction, ManagerPolicy, PortfolioManagerReport
from invest_agent.market_observation import validate_market_observation
from invest_agent.mtss_reduction import holding, reduction, valid_market
from invest_agent.policy import InvestmentPolicy


class TradeProposalError(ValueError):
    """An exact package cannot be safely created or confirmed."""


@dataclass(frozen=True, slots=True)
class RequestedBuy:
    isin: str
    units: int
    limit_price: Decimal

    def __post_init__(self) -> None:
        if not re.fullmatch(r"[A-Z0-9]{12}", self.isin):
            raise TradeProposalError("requested buy requires an exact ISIN")
        if isinstance(self.units, bool) or not isinstance(self.units, int) or self.units <= 0:
            raise TradeProposalError("requested security units must be a positive integer")
        if not self.limit_price.is_finite() or self.limit_price <= 0:
            raise TradeProposalError("requested limit must be finite and positive")


@dataclass(frozen=True, slots=True)
class TradeProposalPolicy:
    proposal_ttl_seconds: int
    order_validity_seconds: int
    maximum_quote_age_seconds: int
    allow_resting_limit_orders_without_depth: bool

    @classmethod
    def from_toml(cls, path: str | Path) -> TradeProposalPolicy:
        with Path(path).open("rb") as source:
            trading = tomllib.load(source)["trading"]
        policy = cls(
            proposal_ttl_seconds=int(trading["approval_ttl_seconds"]),
            order_validity_seconds=int(trading["order_validity_seconds"]),
            maximum_quote_age_seconds=int(trading["maximum_quote_age_seconds"]),
            allow_resting_limit_orders_without_depth=bool(
                trading["allow_resting_limit_orders_without_depth"]
            ),
        )
        if (
            min(
                policy.proposal_ttl_seconds,
                policy.order_validity_seconds,
                policy.maximum_quote_age_seconds,
            )
            <= 0
        ):
            raise ValueError("trading time limits must be positive")
        if policy.order_validity_seconds < policy.proposal_ttl_seconds:
            raise ValueError("order validity cannot be shorter than proposal TTL")
        return policy


@dataclass(frozen=True, slots=True)
class ConfirmationReceipt:
    approval: Approval
    proposal_id: str
    state: str
    orders_created: bool
    confirmation_mode: str = "EXACT_DIGEST_TEXT"
    confirmation_evidence_digest: str | None = None

    def as_dict(self) -> dict[str, Any]:
        return {
            "approval_id": self.approval.approval_id,
            "proposal_id": self.proposal_id,
            "proposal_digest": self.approval.proposal_digest,
            "approved_by": self.approval.approved_by,
            "approved_at": self.approval.approved_at.isoformat(),
            "approval_expires_at": self.approval.expires_at.isoformat(),
            "state": self.state,
            "orders_created": self.orders_created,
            "confirmation_mode": self.confirmation_mode,
            "confirmation_evidence_digest": self.confirmation_evidence_digest,
        }


class ExactTradeProposalBuilder:
    def __init__(
        self,
        *,
        client: BcsReadClient,
        investment_policy: InvestmentPolicy,
        proposal_policy: TradeProposalPolicy,
        manager_policy: ManagerPolicy | None = None,
        now: Callable[[], datetime] | None = None,
    ) -> None:
        self._client = client
        self._investment_policy = investment_policy
        self._proposal_policy = proposal_policy
        self._manager_policy = manager_policy
        self._now = now or (lambda: datetime.now(tz=UTC))

    def build_manager_action(
        self,
        *,
        report: PortfolioManagerReport,
        snapshot: PortfolioSnapshot,
        access_token: BcsAccessToken,
        isin: str,
        side: Side,
        available_cash_rub: Decimal | None = None,
    ) -> ProposalBundle:
        return self.build_manager_actions(
            report=report,
            snapshot=snapshot,
            access_token=access_token,
            actions=((isin, side),),
            available_cash_rub=available_cash_rub,
        )

    def build_manager_actions(
        self,
        *,
        report: PortfolioManagerReport,
        snapshot: PortfolioSnapshot,
        access_token: BcsAccessToken,
        actions: tuple[tuple[str, Side], ...],
        available_cash_rub: Decimal | None = None,
        requested_buys: tuple[RequestedBuy, ...] = (),
        sale_floors: Mapping[str, tuple[int, Decimal]] | None = None,
    ) -> ProposalBundle:
        if report.snapshot_digest != snapshot.digest:
            raise TradeProposalError("manager report and live portfolio snapshot do not match")
        normalized_actions = tuple(
            (isin.strip().upper(), side) for isin, side in actions if isin.strip()
        )
        if not normalized_actions or len(normalized_actions) != len(actions):
            raise TradeProposalError("at least one exact manager action is required")
        if len({isin for isin, _ in normalized_actions}) != len(normalized_actions):
            raise TradeProposalError("an ISIN may occur only once in an exact order list")
        mtss = any(i == MTSS_ISIN for i, _ in normalized_actions)
        if mtss and (
            normalized_actions != ((MTSS_ISIN, Side.SELL),)
            or requested_buys
            or sale_floors is not None
            or not self._manager_policy
            or report.data_failures
        ):
            raise TradeProposalError("MTSS requires a separate verified concentration review")
        if sale_floors is not None:
            if requested_buys or set(normalized_actions) != {
                (isin, Side.SELL) for isin in sale_floors
            }:
                raise TradeProposalError("sale floors require an exact sell-only list")
            for isin, (units, floor) in sale_floors.items():
                if (
                    type(units) is not int
                    or units <= 0
                    or not isinstance(floor, Decimal)
                    or not floor.is_finite()
                    or floor <= 0
                ):
                    raise TradeProposalError("invalid sale terms")
                matches = [d for d in report.decisions if d.isin == isin]
                if (
                    len(matches) != 1
                    or matches[0].action is not ManagerAction.REDUCE_RISK
                    or matches[0].recommended_reduce_units != units
                ):
                    raise TradeProposalError("sale quantity differs from the current reduction")
        requests = {item.isin: item for item in requested_buys}
        fund_buy = LQDT_ISIN in requests
        if any(isin == LQDT_ISIN for isin, _ in normalized_actions) and not (
            fund_buy
            and len(requested_buys) == 1
            and snapshot.is_iis
            and self._manager_policy is not None
        ):
            raise TradeProposalError("LQDT requires a separate exact IIS purchase")
        if requested_buys:
            if len(requests) != len(requested_buys) or set(normalized_actions) != {
                (isin, Side.BUY) for isin in requests
            }:
                raise TradeProposalError("requested buys must match the entire order list")
            if report.data_failures:
                raise TradeProposalError("source failures require review before exact purchases")
            known = {item.isin for item in (*report.decisions, *report.new_bond_candidates)}
            if not fund_buy and set(requests) - known:
                raise TradeProposalError("requested buy has no current issuer/risk evidence")
            targets = tuple(
                (isin, side, Decimal("0"), ("exact quantity and limit chosen by owner",))
                for isin, side in normalized_actions
            )
        elif mtss:
            targets = (
                (
                    MTSS_ISIN,
                    Side.SELL,
                    Decimal(0),
                    ("partial sale toward the issuer concentration warning weight",),
                ),
            )
        else:
            targets = tuple(
                (isin, side, *_manager_target(report, isin, side))
                for isin, side in normalized_actions
            )
        instruments = self._client.fetch_instruments_by_isins(
            access_token,
            tuple(isin for isin, _ in normalized_actions),
        )
        by_isin = {instrument.isin: instrument for instrument in instruments}
        if len(instruments) != len(normalized_actions) or set(by_isin) != {
            isin for isin, _ in normalized_actions
        }:
            raise TradeProposalError("BCS did not resolve every exact instrument once")
        quote_items = self._client.fetch_quotes(
            access_token,
            tuple(
                (by_isin[isin].ticker, by_isin[isin].primary_board)
                for isin, _ in normalized_actions
            ),
        )
        by_pair = {(quote.ticker, quote.class_code): quote for quote in quote_items}
        if len(quote_items) != len(normalized_actions) or len(by_pair) != len(normalized_actions):
            raise TradeProposalError("BCS did not return every current quote once")
        books = {
            isin: self._client.fetch_order_book(
                access_token,
                ticker=instrument.ticker,
                class_code=instrument.primary_board,
            )
            for isin, instrument in by_isin.items()
        }
        created_at = self._now()
        available_cash = snapshot.cash_rub if available_cash_rub is None else available_cash_rub
        if available_cash < 0:
            raise TradeProposalError("available cash cannot be negative")
        if mtss:
            instrument = by_isin[MTSS_ISIN]
            quote = _required_quote(by_pair, instrument)
            if not valid_market(instrument, quote, books[MTSS_ISIN]):
                raise TradeProposalError("MTSS market is not verified")
            try:
                units, _, _ = reduction(
                    snapshot,
                    [(d.isin, d.ticker, d.emitter_id, None, False) for d in report.decisions],
                    quote.bid,
                    self._investment_policy.position_concentration_warning_share,
                )
            except ValueError as exc:
                raise TradeProposalError(str(exc)) from exc
            sale_floors = {MTSS_ISIN: (units, quote.bid)}
        orders = tuple(
            self._exact_order(
                snapshot=snapshot,
                instrument=by_isin[isin],
                quote=_required_quote(by_pair, by_isin[isin]),
                order_book=books[isin],
                side=side,
                target_amount_rub=target_amount,
                available_cash_rub=available_cash,
                created_at=created_at,
                requested_buy=requests.get(isin),
                sale_floor=sale_floors[isin] if sale_floors is not None else None,
            )
            for isin, side, target_amount, _ in targets
        )
        total_buy_cash = sum(
            (order.estimated_cash_rub for order in orders if order.side is Side.BUY),
            start=Decimal("0"),
        )
        if total_buy_cash > available_cash:
            raise TradeProposalError("exact proposed purchases exceed current free cash")
        projected_actions: list[tuple[str, Side, Decimal]] = []
        sale_value_change = Decimal("0")
        for (isin, side), order in zip(normalized_actions, orders, strict=True):
            amount = order.estimated_cash_rub
            if side is Side.SELL:
                position = _find_position(snapshot, by_isin[isin])
                amount = (
                    position.market_value_rub * Decimal(order.quantity_units) / position.quantity
                )
                sale_value_change += order.estimated_cash_rub - amount
                if mtss:
                    sale_value_change -= order.estimated_cash_rub * FEE_RESERVE
            projected_actions.append((isin, side, amount))
        # A fund purchase does not increase the bond denominator or issuer limits.
        exact_actions = tuple(x for x in projected_actions if x[0] not in {LQDT_ISIN, MTSS_ISIN})
        projected_return, comparable_coverage = _projected_return(report, exact_actions)
        if self._manager_policy is not None:
            _validate_exact_issuer_limits(
                report,
                exact_actions,
                self._manager_policy,
                self._investment_policy.maximum_drawdown,
                check_monitored=fund_buy,
            )
        fund_cost = total_buy_cash if fund_buy else Decimal(0)
        managed_after = report.managed_value_rub + sale_value_change - fund_cost * FEE_RESERVE
        if (fund_buy or mtss) and managed_after <= 0:
            raise TradeProposalError("missing managed portfolio value")
        projected_stress_loss = _projected_credit_stress_package(
            replace(report, managed_value_rub=managed_after),
            exact_actions,
        )
        if fund_buy:
            projected_stress_loss += (fund_exposure(snapshot) + fund_cost) / managed_after
        proposal = ProposalBundle(
            proposal_id=str(uuid.uuid4()),
            portfolio_snapshot_digest=snapshot.digest,
            account_ref=snapshot.account_ref,
            holdings_digest=holdings_digest(snapshot, reprice=self._manager_policy is not None),
            issuer_cap=(
                self._manager_policy.max_bond_issuer_share_after_add
                if self._manager_policy is not None
                else None
            ),
            risk_inputs=tuple(
                (
                    item.isin,
                    item.ticker,
                    item.emitter_id,
                    str(item.stress_loss_fraction),
                    getattr(item, "credit_warning", False)
                    or getattr(item, "action", None) is ManagerAction.REDUCE_RISK,
                )
                for item in (*report.decisions, *report.new_bond_candidates)
            )
            if self._manager_policy is not None
            else (),
            created_at=created_at,
            expires_at=created_at + timedelta(seconds=self._proposal_policy.proposal_ttl_seconds),
            orders=orders,
            rationale=tuple(
                dict.fromkeys(
                    (
                        *(reason for _, _, _, rationale in targets for reason in rationale),
                        "BCS catalogue, quote and order book verified with a read-only token",
                        *(
                            (
                                "LQDT limit in RUB per unit, commission reserved separately",
                                "credit stress includes full fund exposure as an upper bound",
                                "comparable return covers bonds only",
                            )
                            if fund_buy
                            else (
                                "MTSS price in RUB per share, before fees",
                                "comparable return covers bonds only",
                            )
                            if mtss
                            else (
                                "estimated cash includes accrued interest but excludes broker fees",
                            )
                        ),
                        "comparable yield coverage after exact orders: "
                        f"{comparable_coverage:.2%}; unobserved yields are excluded",
                        *(
                            ("projected return is unavailable; zero is a schema placeholder",)
                            if comparable_coverage == 0
                            else ()
                        ),
                    )
                )
            ),
            projected_annual_return=projected_return,
            projected_stress_loss=projected_stress_loss,
        )
        self._investment_policy.validate_proposal(proposal)
        return proposal

    def _exact_order(
        self,
        *,
        snapshot: PortfolioSnapshot,
        instrument: BcsInstrument,
        quote: BcsQuote,
        order_book: BcsOrderBook,
        side: Side,
        target_amount_rub: Decimal,
        available_cash_rub: Decimal,
        created_at: datetime,
        requested_buy: RequestedBuy | None = None,
        sale_floor: tuple[int, Decimal] | None = None,
    ) -> OrderIntent:
        blockers: list[str] = []
        fund = instrument.isin == LQDT_ISIN
        stock = instrument.isin == MTSS_ISIN
        if stock:
            if (
                not valid_market(instrument, quote, order_book)
                or side is not Side.SELL
                or sale_floor is None
                or sale_floor[1] != quote.bid
                or requested_buy is not None
            ):
                raise TradeProposalError("invalid MTSS reduction")
        elif fund:
            if (
                not lqdt_contract(instrument)
                or side is not Side.BUY
                or requested_buy is None
                or not snapshot.is_iis
            ):
                raise TradeProposalError("LQDT requires an eligible RUB MOEX fund on IIS")
            if not lqdt_market(quote, order_book, instrument.minimum_step):
                raise TradeProposalError("LQDT quote and book must agree")
        elif instrument.isin == "" or not instrument.is_ruble_bond:
            blockers.append("BCS instrument is not a ruble bond")
        if instrument.is_blocked:
            blockers.append("BCS marks the instrument class as blocked")
        if side is Side.BUY and (
            instrument.is_qualified_only
            or (not instrument.available_for_unqualified and requested_buy is None)
        ):
            blockers.append("BCS does not mark the bond available to an unqualified investor")
        if not quote.trading_is_open:
            blockers.append("BCS reports that trading in the instrument is closed")
        if quote.currency != "RUB":
            blockers.append("BCS quote currency is not RUB")
        if (quote.ticker, quote.class_code) != (
            instrument.ticker,
            instrument.primary_board,
        ):
            blockers.append("BCS quote does not match the resolved instrument")
        if (order_book.ticker, order_book.class_code) != (
            instrument.ticker,
            instrument.primary_board,
        ):
            blockers.append("BCS order book does not match the resolved instrument")
        quote_moment = min(quote.observed_at, order_book.observed_at)
        for observation in (quote, order_book):
            try:
                validate_market_observation(
                    observation,
                    now=created_at,
                    maximum_age_seconds=self._proposal_policy.maximum_quote_age_seconds,
                )
            except ValueError as error:
                blockers.append(f"{instrument.isin}: {error}")
        raw_price = order_book.best_offer if side is Side.BUY else order_book.best_bid
        if raw_price is None:
            raw_price = quote.offer if side is Side.BUY else quote.bid
        if raw_price is None and requested_buy is None:
            blockers.append("BCS has no quote for the requested limit side")
        if instrument.minimum_step <= 0:
            blockers.append("BCS minimum price step is invalid")
        if (not (fund or stock) and instrument.face_value <= 0) or instrument.lot_size <= 0:
            blockers.append("BCS face value or lot size is invalid")
        if blockers:
            raise TradeProposalError("; ".join(blockers))
        if sale_floor is not None:
            units, floor = sale_floor
            if side is not Side.SELL or requested_buy is not None:
                raise TradeProposalError("a sale floor applies only to a sale")
            if floor % instrument.minimum_step or units % instrument.lot_size:
                raise TradeProposalError("sale terms do not match BCS tick or lot size")
            # A limit can wait above the bid. The owner's floor never follows it down.
            if not quote.bid or quote.bid <= 0 or not order_book.best_bid:
                raise TradeProposalError("sale requires an observed bid")
            limit_price = floor
        elif requested_buy is not None:
            if side is not Side.BUY or requested_buy.isin != instrument.isin:
                raise TradeProposalError("requested buy does not match the instrument")
            if requested_buy.units % instrument.lot_size:
                raise TradeProposalError("requested units are not a whole number of lots")
            if requested_buy.limit_price % instrument.minimum_step:
                raise TradeProposalError("requested price is not aligned to the BCS step")
            limit_price = requested_buy.limit_price
        else:
            assert raw_price is not None
            limit_price = _align_price(raw_price, instrument.minimum_step, side)
        if fund:
            if limit_price > raw_price * (
                1 + Decimal(self._investment_policy.max_price_drift_bps) / 10000
            ):
                raise TradeProposalError("LQDT limit exceeds the live ask tolerance")
            if requested_buy.units > affordable_units(available_cash_rub, limit_price):
                raise TradeProposalError("insufficient settlement cash including fee reserve")
        dirty_unit_value = (
            limit_price
            if fund or stock
            else (
                instrument.face_value * limit_price / Decimal("100") + instrument.accrued_interest
            )
        )
        dirty_lot_value = dirty_unit_value * instrument.lot_size
        if dirty_lot_value <= 0:
            raise TradeProposalError("calculated dirty lot value is not positive")

        if requested_buy is not None:
            lots = requested_buy.units // instrument.lot_size
            if dirty_lot_value * lots > available_cash_rub:
                raise TradeProposalError("free cash is insufficient for the requested quantity")
        elif stock:
            lots = sale_floor[0] // instrument.lot_size
            if not 0 < lots * instrument.lot_size < holding(snapshot).available_quantity:
                raise TradeProposalError("MTSS partial reduction exceeds unlocked stock")
        elif side is Side.SELL:
            position = _find_position(snapshot, instrument)
            if position.market_value_rub <= 0:
                raise TradeProposalError("current position market value is not positive")
            # Multiply first: 90 * (1 / 90) can round down to less than one unit.
            requested_units = min(
                position.quantity,
                position.quantity * target_amount_rub / position.market_value_rub,
            )
            requested_lots = int(
                (requested_units / Decimal(instrument.lot_size)).to_integral_value(
                    rounding=ROUND_FLOOR
                )
            )
            if requested_lots <= 0:
                raise TradeProposalError("target reduction is smaller than one BCS lot")
            available_lots = int(
                (position.available_quantity / Decimal(instrument.lot_size)).to_integral_value(
                    rounding=ROUND_FLOOR
                )
            )
            lots = min(requested_lots, available_lots)
            if lots <= 0:
                raise TradeProposalError("the portfolio has no unlocked full lot to sell")
        else:
            requested_lots = int(
                (target_amount_rub / dirty_lot_value).to_integral_value(rounding=ROUND_FLOOR)
            )
            if requested_lots <= 0:
                raise TradeProposalError("target amount is smaller than one BCS lot")
            affordable_lots = int(
                (available_cash_rub / dirty_lot_value).to_integral_value(rounding=ROUND_FLOOR)
            )
            lots = min(requested_lots, affordable_lots)
            if lots <= 0:
                raise TradeProposalError("free cash is insufficient for one BCS lot")

        if not self._proposal_policy.allow_resting_limit_orders_without_depth:
            executable_units = sum(
                level.quantity
                for level in (order_book.asks if side is Side.BUY else order_book.bids)
                if (level.price <= limit_price if side is Side.BUY else level.price >= limit_price)
            )
            executable_lots = executable_units // instrument.lot_size
            if requested_buy is not None and executable_lots < lots:
                raise TradeProposalError("current depth cannot fill the requested quantity")
            lots = min(lots, executable_lots)
            if lots <= 0:
                raise TradeProposalError(
                    "BCS order book has less than one full lot at the limit price"
                )

        if sale_floor is not None and lots * instrument.lot_size != sale_floor[0]:
            raise TradeProposalError("sale requires the full requested amount")
        estimated_cash = dirty_lot_value * lots
        return OrderIntent(
            instrument_uid=f"BCS:{instrument.primary_board}:{instrument.isin}",
            ticker=instrument.ticker,
            class_code=instrument.primary_board,
            instrument_type=(
                InstrumentType.STOCK
                if stock
                else InstrumentType.FUND
                if fund
                else InstrumentType.BOND
            ),
            side=side,
            order_type=OrderType.LIMIT,
            lots=lots,
            limit_price=limit_price,
            currency="RUB",
            lot_size=instrument.lot_size,
            price_step=instrument.minimum_step,
            estimated_cash_rub=estimated_cash,
            reference_price=raw_price,
            quote_observed_at=quote_moment,
            order_valid_until=created_at
            + timedelta(seconds=self._proposal_policy.order_validity_seconds),
            broker_eligibility_check_required=(
                requested_buy is not None and not instrument.available_for_unqualified
            ),
        )


class LocalTradeGateStore:
    """Mode-600 local state for pending packages and approval receipts."""

    def __init__(self, root: Path) -> None:
        self.root = root.resolve()
        self.pending = self.root / "pending"
        self.approved = self.root / "approved"
        self.active = self.root / "active.json"

    def save_proposal(self, proposal: ProposalBundle) -> Path:
        payload = {
            "digest": proposal.digest,
            "state": "PENDING_EXPLICIT_CONFIRMATION",
            "proposal": proposal.canonical_payload(),
        }
        path = self.pending / f"{proposal.digest}.json"
        self._atomic_json(path, payload)
        self._atomic_json(
            self.active,
            {
                "digest": proposal.digest,
                "proposal_id": proposal.proposal_id,
                "state": "ACTIVE_PENDING_CONFIRMATION",
            },
        )
        return path

    def load_proposal(self, digest: str) -> ProposalBundle:
        path = self.pending / f"{_validated_digest(digest)}.json"
        try:
            payload = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError) as error:
            raise TradeProposalError("pending proposal was not found or is invalid") from error
        if not isinstance(payload, dict) or payload.get("digest") != digest:
            raise TradeProposalError("stored proposal digest does not match")
        proposal_payload = payload.get("proposal")
        if not isinstance(proposal_payload, dict):
            raise TradeProposalError("stored proposal payload is invalid")
        proposal = _proposal_from_dict(proposal_payload)
        if proposal.digest != digest:
            raise TradeProposalError("stored exact proposal was modified")
        return proposal

    def save_approval(self, receipt: ConfirmationReceipt) -> Path:
        path = self.approved / f"{receipt.approval.proposal_digest}.json"
        self._atomic_json(path, receipt.as_dict(), exclusive=True)
        return path

    def load_approval(self, digest: str) -> ConfirmationReceipt:
        validated_digest = _validated_digest(digest)
        self.ensure_not_revoked(validated_digest)
        path = self.approved / f"{validated_digest}.json"
        try:
            payload = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError) as error:
            raise TradeProposalError(
                "explicit approval receipt was not found or is invalid"
            ) from error
        if not isinstance(payload, dict):
            raise TradeProposalError("stored approval receipt is invalid")
        try:
            approval = Approval(
                approval_id=str(payload["approval_id"]),
                proposal_digest=str(payload["proposal_digest"]),
                approved_by=str(payload["approved_by"]),
                approved_at=_datetime(payload["approved_at"]),
                expires_at=_datetime(payload["approval_expires_at"]),
            )
            receipt = ConfirmationReceipt(
                approval=approval,
                proposal_id=str(payload["proposal_id"]),
                state=str(payload["state"]),
                orders_created=bool(payload["orders_created"]),
                confirmation_mode=str(payload.get("confirmation_mode", "EXACT_DIGEST_TEXT")),
                confirmation_evidence_digest=(
                    None
                    if payload.get("confirmation_evidence_digest") is None
                    else str(payload["confirmation_evidence_digest"])
                ),
            )
        except (KeyError, TypeError, ValueError) as error:
            raise TradeProposalError("stored approval receipt is invalid") from error
        if approval.proposal_digest != validated_digest:
            raise TradeProposalError("stored approval digest does not match")
        if receipt.state != "APPROVED_AWAITING_ISOLATED_EXECUTOR":
            raise TradeProposalError("stored approval is not executable")
        if receipt.orders_created:
            raise TradeProposalError("stored approval unexpectedly claims created orders")
        if receipt.confirmation_mode not in {"EXACT_DIGEST_TEXT", "CODEX_SEMANTIC", "CODEX_REPLY"}:
            raise TradeProposalError("stored approval confirmation mode is invalid")
        evidence = receipt.confirmation_evidence_digest
        if evidence is not None and (
            len(evidence) != 64
            or any(character not in "0123456789abcdef" for character in evidence)
        ):
            raise TradeProposalError("stored approval confirmation evidence is invalid")
        if receipt.confirmation_mode in {"CODEX_SEMANTIC", "CODEX_REPLY"} and evidence is None:
            raise TradeProposalError("semantic approval has no confirmation evidence")
        return receipt

    def ensure_not_revoked(self, digest: str) -> None:
        if (self.root / "revoked" / f"{_validated_digest(digest)}.json").exists():
            raise ApprovalViolation("owner revoked this purchase authorization")

    def revoke_proposal(self, digest: str, *, reason: str) -> None:
        self.load_proposal(digest)  # Keep the immutable package available for reconciliation.
        path = self.root / "revoked" / f"{_validated_digest(digest)}.json"
        if not path.exists():
            self._atomic_json(
                path,
                {
                    "proposal_digest": digest,
                    "revoked_at": datetime.now(UTC).isoformat(),
                    "reason": reason,
                },
                exclusive=True,
            )

    def approval_exists(self, digest: str) -> bool:
        return (self.approved / f"{_validated_digest(digest)}.json").is_file()

    def active_unapproved_digests(self, *, now: datetime) -> tuple[str, ...]:
        if now.tzinfo is None or now.utcoffset() is None:
            raise ValueError("now must be timezone-aware")
        try:
            pointer = json.loads(self.active.read_text(encoding="utf-8"))
        except FileNotFoundError:
            return ()
        except (OSError, json.JSONDecodeError) as error:
            raise TradeProposalError("active proposal pointer is invalid") from error
        if not isinstance(pointer, dict) or not isinstance(pointer.get("digest"), str):
            raise TradeProposalError("active proposal pointer is invalid")
        digest = pointer["digest"]
        proposal = self.load_proposal(digest)
        if pointer.get("proposal_id") != proposal.proposal_id:
            raise TradeProposalError("active proposal pointer does not match")
        if (
            now >= proposal.expires_at
            or self.approval_exists(digest)
            or (self.root / "revoked" / f"{digest}.json").exists()
        ):
            return ()
        return (digest,)

    @staticmethod
    def _atomic_json(
        path: Path,
        payload: Mapping[str, Any],
        *,
        exclusive: bool = False,
    ) -> None:
        path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        path.parent.chmod(0o700)
        descriptor = -1
        temporary: Path | None = None
        try:
            descriptor, name = tempfile.mkstemp(prefix=f".{path.name}.", dir=path.parent)
            temporary = Path(name)
            os.fchmod(descriptor, 0o600)
            with os.fdopen(descriptor, "w", encoding="utf-8", closefd=True) as target:
                descriptor = -1
                json.dump(payload, target, ensure_ascii=False, indent=2)
                target.write("\n")
                target.flush()
                os.fsync(target.fileno())
            if exclusive:
                os.link(temporary, path)
                temporary.unlink()
                temporary = None
            else:
                os.replace(temporary, path)
                temporary = None
            path.chmod(0o600)
        except FileExistsError as error:
            raise TradeProposalError("proposal was already confirmed") from error
        except OSError as error:
            raise TradeProposalError("could not persist local trade-gate state") from error
        finally:
            if descriptor >= 0:
                os.close(descriptor)
            if temporary is not None:
                temporary.unlink(missing_ok=True)


class CodexConfirmationGate:
    def __init__(
        self,
        *,
        store: LocalTradeGateStore,
        approval_ttl_seconds: int,
        now: Callable[[], datetime] | None = None,
    ) -> None:
        self._store = store
        self._approval_ttl_seconds = approval_ttl_seconds
        self._now = now or (lambda: datetime.now(tz=UTC))

    def confirm_semantic(
        self,
        *,
        proposal_digest: str,
        user_message: str | None = None,
        reply_context: dict | None = None,
        approved_by: str = "portfolio-owner-via-codex-semantic",
    ) -> ConfirmationReceipt:
        digest = _validated_digest(proposal_digest)
        self._store.ensure_not_revoked(digest)
        if self._store.approval_exists(digest):
            raise ApprovalViolation("proposal was already confirmed")
        proposal = self._store.load_proposal(digest)
        now = self._now()
        if now >= proposal.expires_at:
            raise ApprovalViolation("proposal has expired")
        if self._store.active_unapproved_digests(now=now) != (digest,):
            raise ApprovalViolation("semantic confirmation requires exactly one active proposal")
        # A stale list is a state problem. Rewording a reply cannot fix it.
        if reply_context is not None:
            from invest_agent.trade_dialog import reply_evidence

            if user_message is not None:
                raise ApprovalViolation("provide one original reply, not two")
            evidence = reply_evidence(self._store, proposal, reply_context, now)
            mode = "CODEX_REPLY"
            approved_by = "portfolio-owner-via-codex-direct-reply"
        else:
            if user_message is None:
                raise ApprovalViolation("missing confirmation")
            normalized_message = validate_semantic_confirmation(user_message)
            _validate_semantic_scope(normalized_message, proposal)
            if _COORDINATED_INSTRUCTION.fullmatch(normalized_message):
                from invest_agent.trade_dialog import verify_direction_context

                verify_direction_context(self._store, proposal, now)
            evidence = _confirmation_evidence_digest(user_message)
            mode = "CODEX_SEMANTIC"
        approval_expires = min(
            proposal.expires_at,
            now + timedelta(seconds=self._approval_ttl_seconds),
        )
        approval = Approval(
            approval_id=str(uuid.uuid4()),
            proposal_digest=digest,
            approved_by=approved_by,
            approved_at=now,
            expires_at=approval_expires,
        )
        validate_approval(proposal, approval, now=now)
        receipt = ConfirmationReceipt(
            approval=approval,
            proposal_id=proposal.proposal_id,
            state="APPROVED_AWAITING_ISOLATED_EXECUTOR",
            orders_created=False,
            confirmation_mode=mode,
            confirmation_evidence_digest=evidence,
        )
        if self._store.active_unapproved_digests(now=self._now()) != (digest,):
            raise ApprovalViolation("proposal changed during confirmation")
        self._store.save_approval(receipt)
        return receipt


def proposal_as_dict(proposal: ProposalBundle) -> dict[str, Any]:
    payload = proposal.canonical_payload()
    payload.pop("account_ref", None)
    payload.pop("holdings_digest", None)
    payload.pop("risk_inputs", None)
    payload.pop("issuer_cap", None)
    payload["proposal_digest"] = proposal.digest
    payload["confirmation_mode"] = "CODEX_SEMANTIC"
    side_examples = {
        frozenset({Side.BUY}): "Закупай",
        frozenset({Side.SELL}): "Продавай",
    }
    payload["confirmation_examples"] = [
        "Подтверждаю выставление всех предложенных заявок",
    ]
    side_example = side_examples.get(frozenset(order.side for order in proposal.orders))
    if side_example is not None:
        payload["confirmation_examples"].insert(0, side_example)
    payload["state"] = "PENDING_EXPLICIT_CONFIRMATION"
    payload["orders_created"] = False
    payload["broker_executor_available"] = True
    return payload


# Acknowledgements can surround an explicit instruction, but cannot replace it.
# Only a single trade clause is allowed. The complete message is checked for
# vetoes first, and the original, unmodified text remains the receipt evidence.
_ASSENT = r"(?:я )?(?:согласовываю|подтверждаю|одобряю)"
# An explicit imperative may accompany an instruction to repair the interface.
# Consume the entire sentence, never search it for an affirmative fragment.
# Unrecognised objects, arbitrary comments, modified terms and additional
# trade instructions must not be interpreted as a correction to the parser.
_REPAIR = (
    r"(?:исправь|поправь|правь|доработай|почини)"
    r"(?: (?:код|интерфейс|парсер|подтверждение|ошибку))?"
)
_IMPERATIVE = r"(?:покупай|купи|закупай|закупи|докупай|докупи|продавай|продай)"
_ADDRESS = r"(?:пожалуйста|уже|наконец-то|ты (?:уже )?(?:достал|утомил|задолбал|заебал)а?)"
_COORDINATED_INSTRUCTION = re.compile(
    rf"(?:(?:да|давай|пожалуйста)[, ]+)?"
    rf"(?:{_REPAIR} и {_IMPERATIVE}|{_IMPERATIVE} и {_REPAIR})"
    rf"(?:[, .!]+{_ADDRESS})?"
)
_ACTION = (
    r"(?:купи|покупай|покупаем|докупи|докупай|докупаем|закупи|закупай|закупаем|"
    r"продай|продавай|продаем|перевыставляй|давай (?:покупать|закупать|продавать))"
)
_TRADE_CLAUSE = re.compile(
    r"(?:(?:да|ок|давай)[, .!]+)*"
    rf"(?:(?:{_ASSENT}[, .!]+(?:давай[, .!]+)?)?{_ACTION}"
    r"(?: (?:этот пакет|(?:все )?(?:предложенные )?(?:активы|позиции|бумаги|заявки)))?"
    r"|(?:я )?соглас(?:ен|на) на (?:продажу|покупку|закупку)"
    rf"|{_ASSENT} (?:выставление (?:всех |обеих )?"
    r"(?:предложенных )?заявок(?: на (?:покупку|продажу))?"
    r"|(?:покупку|закупку|продажу)(?: (?:всех )?(?:предложенных )?(?:бумаг|активов|позиций))?)"
    r"|делаешь закупку \(даю свое подтверждение\)?)"
    rf"(?:[, .!]+(?:давай|{_ASSENT}|(?:(?:все|я) )?(?:ок|окей|ok)))?"
)


def validate_semantic_confirmation(user_message: str) -> str:
    if not isinstance(user_message, str):
        raise ApprovalViolation("semantic confirmation must be text")
    normalized_full = unicodedata.normalize("NFKC", user_message).casefold().replace("ё", "е")
    lines = [re.sub(r"\s+", " ", line).strip() for line in normalized_full.splitlines()]
    lines = [line for line in lines if line]
    normalized = " ".join(lines)
    if not normalized or len(normalized) > 4000:
        raise ApprovalViolation("semantic confirmation is empty or unexpectedly long")
    # A reply about development, a quotation or a veto on any line must
    # never reach the trade gate as an affirmative fragment.
    if re.search(
        r"[?\d«»\"'<>“”]|(?:^|\s)imp[- ]|\b(?:не|нет|стоп|отмен\w*|передум\w*|"
        r"подожд\w*|погод\w*|позже|потом|если|когда|пока|но|только|кроме|"
        r"без|после|вместо|часть\w*|половин\w*|услов\w*|улучш\w*|апрув\w*)\b",
        normalized,
    ):
        raise ApprovalViolation("text contradicts or qualifies the trade confirmation")
    if _COORDINATED_INSTRUCTION.fullmatch(normalized.rstrip(".!")):
        return normalized.rstrip(".!")
    # A separate request about confirmation wording is never itself an approval.
    clauses = [
        line
        for line in lines
        if not (
            re.fullmatch(
                r"(?:и )?(?:(?:исправь код и )?упрости интерфейс|"
                r"убери (?:технический )?термин из интерфейса|"
                r"упрости (?:это правило|правило подтверждения|подтверждение)"
                r"(?:,? я тебе доверяю)?)[.!]?",
                line,
            )
        )
    ]
    if not clauses:
        raise ApprovalViolation("text contradicts or qualifies the trade confirmation")
    clause = " ".join(clauses).removeprefix("- ").rstrip(".!")
    if not _TRADE_CLAUSE.fullmatch(clause):
        raise ApprovalViolation(
            "semantic confirmation must explicitly authorize the proposed trades"
        )
    return clause


def _confirmation_evidence_digest(value: str) -> str:
    return hashlib.sha256(value.encode("utf-8")).hexdigest()


def _validate_semantic_scope(
    normalized_message: str,
    proposal: ProposalBundle,
) -> None:
    # "Обеих" is the only explicit count admitted by the confirmation grammar.
    # It refers to orders in the entire package, even when no side is specified.
    if "обеих" in normalized_message.split() and len(proposal.orders) != 2:
        raise ApprovalViolation("semantic confirmation order count does not match the proposal")
    proposal_sides = {order.side for order in proposal.orders}
    mentions_buy = bool(re.search(r"\b(?:купи|покуп\w*|докуп\w*|закуп\w*)", normalized_message))
    mentions_sell = re.search(r"\b(?:прода\w*|продаж\w*)", normalized_message) is not None
    mentioned_sides = {
        side
        for side, mentioned in (
            (Side.BUY, mentions_buy),
            (Side.SELL, mentions_sell),
        )
        if mentioned
    }
    if not mentioned_sides:
        return
    if mentioned_sides != proposal_sides:
        raise ApprovalViolation("semantic confirmation side does not match all proposed trades")


def _manager_target(
    report: PortfolioManagerReport,
    isin: str,
    side: Side,
) -> tuple[Decimal, tuple[str, ...]]:
    for decision in report.decisions:
        if decision.isin != isin:
            continue
        amount = (
            decision.recommended_reduce_rub if side is Side.SELL else decision.recommended_add_rub
        )
        if amount <= 0:
            raise TradeProposalError("manager report has no matching positive action amount")
        return amount, decision.reasons
    if side is Side.BUY:
        for candidate in report.new_bond_candidates:
            if candidate.isin == isin and candidate.recommended_add_rub > 0:
                return candidate.recommended_add_rub, candidate.reasons
    raise TradeProposalError("manager report has no matching exact action")


def _projected_bond_values(
    report: PortfolioManagerReport,
    actions: tuple[tuple[str, Side, Decimal], ...],
) -> dict[str, Decimal]:
    values = {decision.isin: decision.market_value_rub for decision in report.decisions}
    for isin, side, amount in actions:
        current = values.get(isin, Decimal("0"))
        values[isin] = (
            max(Decimal("0"), current - amount) if side is Side.SELL else current + amount
        )
    return values


def _projected_return(
    report: PortfolioManagerReport,
    actions: tuple[tuple[str, Side, Decimal], ...],
) -> tuple[Decimal, Decimal]:
    values = _projected_bond_values(report, actions)
    yields = {
        item.isin: item.comparable_yield_percent
        for item in (*report.decisions, *report.new_bond_candidates)
    }
    covered = {
        isin: value for isin, value in values.items() if value > 0 and yields.get(isin) is not None
    }
    covered_value = sum(covered.values(), Decimal("0"))
    if covered_value == 0:
        return Decimal("0"), Decimal("0")
    weighted_yield = sum((value * yields[isin] for isin, value in covered.items()), Decimal("0"))
    bond_value = report.bond_value_rub + sum(
        (amount if side is Side.BUY else -amount for _, side, amount in actions),
        Decimal("0"),
    )
    return (
        weighted_yield / covered_value / Decimal("100"),
        covered_value / bond_value if bond_value > 0 else Decimal("0"),
    )


def _validate_exact_issuer_limits(
    report: PortfolioManagerReport,
    actions: tuple[tuple[str, Side, Decimal], ...],
    policy: ManagerPolicy,
    maximum_drawdown: Decimal,
    *,
    check_monitored: bool = False,
) -> None:
    buy_isins = {isin for isin, side, _ in actions if side is Side.BUY}
    if not buy_isins and not check_monitored:
        return
    by_isin = {item.isin: item for item in (*report.decisions, *report.new_bond_candidates)}
    checked_emitters = {by_isin[isin].emitter_id for isin in buy_isins}
    checked_emitters.update(
        item.emitter_id
        for item in report.decisions
        if item.action is ManagerAction.REDUCE_RISK or item.credit_warning
    )
    issuer_values: dict[int, Decimal] = {}
    issuer_stress: dict[int, Decimal] = {}
    for isin, value in _projected_bond_values(report, actions).items():
        item = by_isin[isin]
        issuer_values[item.emitter_id] = issuer_values.get(item.emitter_id, Decimal("0")) + value
        issuer_stress[item.emitter_id] = (
            issuer_stress.get(item.emitter_id, Decimal("0")) + value * item.stress_loss_fraction
        )
    bond_value = report.bond_value_rub + sum(
        (amount if side is Side.BUY else -amount for _, side, amount in actions),
        Decimal("0"),
    )
    issuer_value_limit = bond_value * policy.max_bond_issuer_share_after_add
    issuer_stress_limit = issuer_value_limit * maximum_drawdown
    for emitter_id in sorted(checked_emitters):
        if issuer_values.get(emitter_id, Decimal("0")) > issuer_value_limit:
            raise TradeProposalError(
                f"exact order list exceeds issuer {emitter_id} concentration limit"
            )
        if issuer_stress.get(emitter_id, Decimal("0")) > issuer_stress_limit:
            raise TradeProposalError(
                f"exact order list exceeds issuer {emitter_id} credit stress limit"
            )


def _projected_credit_stress_package(
    report: PortfolioManagerReport,
    actions: tuple[tuple[str, Side, Decimal], ...],
) -> Decimal:
    by_isin = {isin: (side, amount) for isin, side, amount in actions}
    stressed_value = Decimal("0")
    for decision in report.decisions:
        value = decision.market_value_rub
        action = by_isin.get(decision.isin)
        if action is not None:
            side, amount = action
            value = max(Decimal("0"), value - amount) if side is Side.SELL else value + amount
        stressed_value += value * decision.stress_loss_fraction
    current_isins = {decision.isin for decision in report.decisions}
    for isin, (side, amount) in by_isin.items():
        if side is not Side.BUY or isin in current_isins:
            continue
        candidate = next(
            (item for item in report.new_bond_candidates if item.isin == isin),
            None,
        )
        if candidate is not None:
            stressed_value += amount * candidate.stress_loss_fraction
    return (
        Decimal("0") if report.managed_value_rub == 0 else stressed_value / report.managed_value_rub
    )


def _align_price(price: Decimal, step: Decimal, side: Side) -> Decimal:
    rounding = ROUND_CEILING if side is Side.BUY else ROUND_FLOOR
    steps = (price / step).to_integral_value(rounding=rounding)
    return steps * step


def _find_position(snapshot: PortfolioSnapshot, instrument: BcsInstrument):
    if instrument.is_mtss_moex:
        return holding(snapshot)
    matches = [
        position
        for position in snapshot.positions
        if position.instrument_type is InstrumentType.BOND
        and position.ticker in {instrument.ticker, instrument.isin}
        and position.class_code == instrument.primary_board
    ]
    if len(matches) != 1:
        raise TradeProposalError("portfolio does not contain exactly one matching bond position")
    return matches[0]


def _required_quote(
    quotes: Mapping[tuple[str, str], BcsQuote],
    instrument: BcsInstrument,
) -> BcsQuote:
    try:
        return quotes[(instrument.ticker, instrument.primary_board)]
    except KeyError as error:
        raise TradeProposalError("BCS did not return every current quote once") from error


def _validated_digest(value: str) -> str:
    if len(value) != 64 or any(character not in "0123456789abcdef" for character in value):
        raise TradeProposalError("proposal digest must be a lowercase SHA-256 value")
    return value


def _proposal_from_dict(payload: Mapping[str, Any]) -> ProposalBundle:
    try:
        orders = tuple(_order_from_dict(item) for item in payload["orders"])
        rationale = tuple(str(item) for item in payload["rationale"])
        return ProposalBundle(
            proposal_id=str(payload["proposal_id"]),
            portfolio_snapshot_digest=str(payload["portfolio_snapshot_digest"]),
            account_ref=payload.get("account_ref"),
            holdings_digest=payload.get("holdings_digest"),
            risk_inputs=tuple(tuple(row) for row in payload.get("risk_inputs", ())),
            issuer_cap=Decimal(payload["issuer_cap"]) if "issuer_cap" in payload else None,
            created_at=_datetime(payload["created_at"]),
            expires_at=_datetime(payload["expires_at"]),
            orders=orders,
            rationale=rationale,
            projected_annual_return=Decimal(str(payload["projected_annual_return"])),
            projected_stress_loss=Decimal(str(payload["projected_stress_loss"])),
        )
    except (KeyError, TypeError, ValueError) as error:
        raise TradeProposalError("stored proposal payload is invalid") from error


def _order_from_dict(payload: Mapping[str, Any]) -> OrderIntent:
    return OrderIntent(
        instrument_uid=str(payload["instrument_uid"]),
        ticker=str(payload["ticker"]),
        class_code=str(payload["class_code"]),
        instrument_type=InstrumentType(str(payload["instrument_type"])),
        side=Side(str(payload["side"])),
        order_type=OrderType(str(payload["order_type"])),
        lots=int(payload["lots"]),
        limit_price=(
            None if payload["limit_price"] is None else Decimal(str(payload["limit_price"]))
        ),
        currency=str(payload["currency"]),
        lot_size=int(payload["lot_size"]),
        price_step=Decimal(str(payload["price_step"])),
        estimated_cash_rub=Decimal(str(payload["estimated_cash_rub"])),
        quote_observed_at=_datetime(payload["quote_observed_at"]),
        order_valid_until=_datetime(payload["order_valid_until"]),
        tradable=bool(payload["tradable"]),
        blocked_reason=(
            None if payload["blocked_reason"] is None else str(payload["blocked_reason"])
        ),
        broker_eligibility_check_required=payload.get("broker_eligibility_check_required", False),
        reference_price=Decimal(payload["reference_price"])
        if "reference_price" in payload
        else None,
    )


def _datetime(value: Any) -> datetime:
    if not isinstance(value, str):
        raise ValueError("datetime value must be text")
    result = datetime.fromisoformat(value)
    if result.tzinfo is None or result.utcoffset() is None:
        raise ValueError("datetime value must be timezone-aware")
    return result
