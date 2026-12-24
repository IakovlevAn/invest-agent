"""Owner-selected purchases: exact quantities, bounded limits, no universe rescan."""

from __future__ import annotations

import fcntl
import hashlib
import json
import os
import uuid
from contextlib import contextmanager
from dataclasses import replace
from datetime import UTC, datetime
from decimal import Decimal, InvalidOperation
from pathlib import Path

from invest_agent.approval import validate_approval
from invest_agent.audit import PortfolioAuditor
from invest_agent.bond_report import BondPortfolioEnricher, EnrichedBondPosition
from invest_agent.brokers.bcs import LQDT_ISIN, BcsApiError
from invest_agent.credit import CreditAnalysisPolicy, CreditPortfolioAnalyzer, SignalSeverity
from invest_agent.domain import InstrumentType, Position, Side
from invest_agent.liquidity_fund import FEE_RESERVE, lqdt_contract
from invest_agent.manager import ManagerPolicy, NewBondManagerDecision, PortfolioManager
from invest_agent.market.moex import MoexIssClient
from invest_agent.order_book_analysis import summarize_order_book
from invest_agent.order_review import render_order_review
from invest_agent.policy import InvestmentPolicy
from invest_agent.ratings.cbr import CbrRatingsClient
from invest_agent.trade_proposal import (
    ExactTradeProposalBuilder,
    LocalTradeGateStore,
    RequestedBuy,
    TradeProposalError,
    TradeProposalPolicy,
    proposal_as_dict,
)
from invest_agent.universe import _candidate_market_report, _worst_band

_REFRESH_REASON = "Expired unsubmitted technical proposal refreshed"


def read_purchase_request(path: Path):
    try:
        payload = json.loads(path.read_text(encoding="utf-8"))
        request_id = str(uuid.UUID(payload["request_id"]))
        expires_at = datetime.fromisoformat(payload["expires_at"])
        if expires_at.tzinfo is None or expires_at.utcoffset() is None:
            raise ValueError("request expiry must have a timezone")
        buys = tuple(
            RequestedBuy(item["isin"], item["units"], Decimal(str(item["limit_price"])))
            for item in payload["buys"]
        )
        if not buys or len({item.isin for item in buys}) != len(buys):
            raise ValueError("empty or duplicated purchases")
        if set(payload) != {"request_id", "buys", "expires_at"} or any(
            set(item) != {"isin", "units", "limit_price"} for item in payload["buys"]
        ):
            raise ValueError("unknown request fields")
    except (OSError, ValueError, KeyError, TypeError, InvalidOperation) as error:
        raise TradeProposalError("invalid exact purchase request") from error
    canonical = {
        "request_id": request_id,
        "expires_at": expires_at.isoformat(),
        "buys": [
            {"isin": item.isin, "units": item.units, "limit_price": str(item.limit_price)}
            for item in buys
        ],
    }
    digest = hashlib.sha256(json.dumps(canonical, sort_keys=True).encode()).hexdigest()
    return request_id, digest, buys, expires_at


def _bound_proposal(request_id, digest, store):
    manifest = store.root / "requests" / f"{request_id}.request.json"
    if manifest.exists():
        saved = json.loads(manifest.read_text(encoding="utf-8"))
        if saved.get("request_digest") != digest:
            raise TradeProposalError("purchase request changed; use a new explicit confirmation")
    binding_path = store.root / "requests" / f"{request_id}.json"
    if not binding_path.exists():
        return None
    binding = json.loads(binding_path.read_text(encoding="utf-8"))
    if binding.get("request_digest") != digest:
        raise TradeProposalError("purchase request changed; use a new explicit confirmation")
    # Repeated invocations return the SAME immutable package, including after
    # execution. A new quote must never silently create a duplicate purchase.
    return store.load_proposal(binding["proposal_digest"])


def prior_requested_proposal(path: Path, store: LocalTradeGateStore):
    request_id, digest, _, _ = read_purchase_request(path)
    if (store.root / "requests" / f"{request_id}.cancelled.json").exists():
        raise TradeProposalError("purchase request was cancelled by its owner")
    return _bound_proposal(request_id, digest, store)


def _execution_journal(proposal, store):
    journal_path = store.root / "executions" / f"{proposal.digest}.json"
    if not journal_path.exists():
        return None
    journal = json.loads(journal_path.read_text(encoding="utf-8"))
    if (
        not isinstance(journal, dict)
        or journal.get("proposal_digest") != proposal.digest
        or journal.get("proposal_id", proposal.proposal_id) != proposal.proposal_id
        or not isinstance(journal.get("state"), str)
        or not isinstance(journal.get("orders"), list)
        or len(journal["orders"]) != len(proposal.orders)
        or any(
            not isinstance(item, dict) or not isinstance(item.get("state"), str)
            for item in journal["orders"]
        )
    ):
        raise TradeProposalError("execution journal is invalid; reconcile before any retry")
    return journal


def _can_refresh_unsubmitted(journal) -> bool:
    return journal is None or (
        journal["state"] == "BLOCKED_BEFORE_SUBMISSION"
        and all(item["state"] == "PLANNED" for item in journal["orders"])
    )


def reusable_requested_proposal(path: Path, store: LocalTradeGateStore):
    proposal = prior_requested_proposal(path, store)
    if (
        proposal is not None
        and datetime.now(UTC) >= proposal.expires_at
        and _can_refresh_unsubmitted(_execution_journal(proposal, store))
    ):
        return None
    return proposal


def _execution_status(payload, journal):
    """Local observations only. An intent is not a broker acknowledgement."""
    state = journal["state"]
    states = {item["state"] for item in journal["orders"]}
    pending = states == {"PLANNED"} and state in {
        "CLAIMED",
        "PREFLIGHT_PASSED",
        "BLOCKED_BEFORE_SUBMISSION",
    }
    complete = (
        state == "COMPLETE"
        and states
        <= {
            "FILLED",
            "CANCELLED",
            "REPLACED",
            "REJECTED",
            "PLANNED",
        }
        and states != {"PLANNED"}
    )
    needs_check = not (pending or complete)
    created = bool(states & {"SUBMITTED", "FILLED", "CANCELLED", "REPLACED", "ACTIVE"})
    payload.update(
        execution_state=state,
        state="RECONCILIATION_REQUIRED" if needs_check else state,
        reconciliation_required=needs_check,
        orders_created=None if needs_check and not created else created,
        execution_updated_at=journal.get("updated_at"),
    )
    for order, entry in zip(payload["orders"], journal["orders"], strict=True):
        order.update(
            {
                key: entry[key]
                for key in (
                    "state",
                    "executed_quantity",
                    "remained_quantity",
                    "transaction_time",
                )
                if key in entry
            }
        )
    return payload


def saved_purchase_status(path: Path, store: LocalTradeGateStore, *, now=None):
    """Inspect an existing request offline, without changing its local state.

    None allows normal preparation, including a safe technical refresh while
    the owner's original request is still valid.
    """
    request = read_purchase_request(path)
    proposal = _bound_proposal(request[0], request[1], store)
    return _saved_status(request, proposal, store, now or datetime.now(UTC))


def _saved_status(request, proposal, store, now):
    request_id, digest, _, expires = request
    cancellation = store.root / "requests" / f"{request_id}.cancelled.json"
    cancelled = cancellation.exists()
    if cancelled:
        record = json.loads(cancellation.read_text(encoding="utf-8"))
        if not isinstance(record, dict) or record.get("request_digest") != digest:
            raise TradeProposalError("cancelled purchase request changed")
    payload = {
        "request_id": request_id,
        "request_expires_at": expires.isoformat(),
        "request_expired": now >= expires,
        "request_cancelled": cancelled,
        "existing_request": True,
        "approval_already_recorded": False,
        "orders_created": False,
        "reconciliation_required": False,
    }
    stop = "CANCELLED_BY_OWNER" if cancelled else "REQUEST_EXPIRED" if now >= expires else None
    if proposal is None:
        return {**payload, "state": stop} if stop else None

    journal = _execution_journal(proposal, store)
    revoked = store.root / "revoked" / f"{proposal.digest}.json"
    payload.update(proposal_as_dict(proposal))
    examples = payload.pop("confirmation_examples")
    payload.update(
        approval_already_recorded=store.approval_exists(proposal.digest),
        authorization_revoked=revoked.exists(),
    )
    if not _can_refresh_unsubmitted(journal):
        return _execution_status(payload, journal)
    if stop:
        return {**payload, "state": stop}
    if payload["authorization_revoked"]:
        # A previous refresh may have stopped at a closed trading session.
        revocation = json.loads(revoked.read_text(encoding="utf-8"))
        if (
            now >= proposal.expires_at
            and isinstance(revocation, dict)
            and revocation.get("reason") == _REFRESH_REASON
        ):
            return None
        return {**payload, "state": "REVOKED"}
    if now >= proposal.expires_at:
        return None
    if journal is not None:
        return _execution_status(payload, journal)
    if payload["approval_already_recorded"]:
        receipt = store.load_approval(proposal.digest)
        if receipt.proposal_id != proposal.proposal_id:
            raise TradeProposalError("approval does not match the saved proposal")
        payload["approval_expires_at"] = receipt.approval.expires_at.isoformat()
        if now >= receipt.approval.expires_at:
            return {**payload, "state": "APPROVAL_EXPIRED"}
        validate_approval(proposal, receipt.approval, now=now)
        return {**payload, "state": receipt.state}
    if store.active_unapproved_digests(now=now) != (proposal.digest,):
        return {**payload, "state": "SUPERSEDED"}
    return {**payload, "confirmation_examples": examples}


@contextmanager
def _request_lock(request_id, store):
    request_root = store.root / "requests"
    request_root.mkdir(parents=True, exist_ok=True, mode=0o700)
    descriptor = os.open(request_root / f"{request_id}.lock", os.O_CREAT | os.O_RDWR, 0o600)
    with os.fdopen(descriptor, "w") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        yield


def cancel_purchase_request(path: Path, store: LocalTradeGateStore, *, reason: str):
    request_id, request_digest, _, _ = read_purchase_request(path)
    with _request_lock(request_id, store):
        cancelled = store.root / "requests" / f"{request_id}.cancelled.json"
        if cancelled.exists():
            return json.loads(cancelled.read_text(encoding="utf-8"))
        proposal = prior_requested_proposal(path, store)
        if proposal is not None:
            store.revoke_proposal(proposal.digest, reason=reason)
        payload = {
            "request_id": request_id,
            "request_digest": request_digest,
            "state": "CANCELLED_BY_OWNER",
            "cancelled_at": datetime.now(UTC).isoformat(),
            "reason": reason,
            "broker_orders_created_by_cancellation": False,
            "proposal_digest": None if proposal is None else proposal.digest,
        }
        store._atomic_json(cancelled, payload, exclusive=True)
        store._atomic_json(store.root / "requests" / f"{request_id}.status.json", payload)
        return payload


def build_requested_purchase(*, path, session, bcs, policy_file, store):
    request = read_purchase_request(path)
    with _request_lock(request[0], store):
        if read_purchase_request(path) != request:
            raise TradeProposalError("purchase request changed while waiting for the lock")
        return _build_requested_purchase(
            request=request, session=session, bcs=bcs, policy_file=policy_file, store=store
        )


def _build_requested_purchase(*, request, session, bcs, policy_file, store):
    request_id, request_digest, buys, request_expires = request
    prior = _bound_proposal(request_id, request_digest, store)
    saved = _saved_status(request, prior, store, datetime.now(UTC))
    if saved is not None:
        return saved
    if prior is not None:
        store.revoke_proposal(prior.digest, reason=_REFRESH_REASON)
    manifest = store.root / "requests" / f"{request_id}.request.json"
    if not manifest.exists():
        store._atomic_json(
            manifest,
            {
                "request_digest": request_digest,
                "expires_at": request_expires.isoformat(),
                "buys": [
                    {"isin": x.isin, "units": x.units, "limit_price": str(x.limit_price)}
                    for x in buys
                ],
            },
            exclusive=True,
        )
    snapshot = session.snapshot
    fund_buy = any(b.isin == LQDT_ISIN for b in buys)
    if fund_buy and (len(buys) != 1 or not snapshot.is_iis):
        raise TradeProposalError("LQDT requires a separate exact IIS purchase")
    instruments = bcs.fetch_instruments_by_isins(session.access_token, tuple(x.isin for x in buys))
    by_isin = {item.isin: item for item in instruments}
    if len(instruments) != len(buys) or set(by_isin) != {item.isin for item in buys}:
        raise TradeProposalError("BCS did not resolve every requested issue")
    if fund_buy and not lqdt_contract(by_isin[LQDT_ISIN]):
        raise TradeProposalError("LQDT is unavailable for this MOEX fund purchase")
    quotes = bcs.fetch_quotes(
        session.access_token, tuple((item.ticker, item.primary_board) for item in instruments)
    )
    if {(q.ticker, q.class_code) for q in quotes} != {
        (item.ticker, item.primary_board) for item in instruments
    }:
        raise TradeProposalError("BCS did not return every requested quote")
    if any(not quote.trading_is_open for quote in quotes):
        payload = {
            "request_id": request_id,
            "request_digest": request_digest,
            "state": "WAITING_FOR_SESSION",
            "orders_created": False,
            "checked_at": datetime.now(UTC).isoformat(),
            "request_expires_at": request_expires.isoformat(),
            "issues": [
                {"ticker": q.ticker, "trading_status": q.security_trading_status} for q in quotes
            ],
        }
        store._atomic_json(store.root / "requests" / f"{request_id}.status.json", payload)
        return payload
    investment_policy = InvestmentPolicy.from_toml(policy_file)
    manager_policy = ManagerPolicy.from_toml(policy_file)
    credit_policy = CreditAnalysisPolicy.from_toml(policy_file)
    moex, ratings = MoexIssClient(), CbrRatingsClient()
    audit = PortfolioAuditor(investment_policy).audit(snapshot)
    bonds = BondPortfolioEnricher(moex).enrich(snapshot)
    credit = CreditPortfolioAnalyzer(ratings, credit_policy).analyze(bonds)
    report = PortfolioManager(investment_policy, manager_policy).recommend(audit, bonds, credit)
    existing = {item.isin for item in report.decisions}
    records = []
    for buy in buys:
        if buy.isin in existing or buy.isin == LQDT_ISIN:
            continue
        instrument = by_isin[buy.isin]
        bond = moex.fetch_bond(buy.isin)
        if bond.facts.isin != buy.isin:
            raise TradeProposalError("MOEX issue identity mismatch")
        emitter = moex.fetch_emitter(bond.facts.emitter_id)
        unit_value = instrument.face_value * buy.limit_price / 100 + instrument.accrued_interest
        # Candidate-only one-lot evidence, as in the existing universe screener.
        # It is never added to the actual BCS snapshot or actual holdings.
        position = Position(
            instrument_uid=f"MOEX:{instrument.primary_board}:{buy.isin}",
            ticker=buy.isin,
            class_code=instrument.primary_board,
            instrument_type=InstrumentType.BOND,
            quantity=Decimal(instrument.lot_size),
            market_price=unit_value,
            market_value_rub=unit_value * instrument.lot_size,
            tradable=True,
            display_name=instrument.display_name,
        )
        records.append(EnrichedBondPosition(position, bond, emitter, ()))
    candidate_credit = (
        CreditPortfolioAnalyzer(ratings, credit_policy).analyze(
            _candidate_market_report(snapshot, records, datetime.now(UTC))
        )
        if records
        else None
    )
    if candidate_credit is not None and candidate_credit.failures:
        raise TradeProposalError("requested issue credit evidence is unavailable")
    passports = (
        {} if candidate_credit is None else {item.isin: item for item in candidate_credit.passports}
    )
    candidates = []
    for record in records:
        isin = record.moex.facts.isin
        passport = passports.get(isin)
        if (
            passport is None
            or not passport.current_ratings
            or any(signal.severity is SignalSeverity.CRITICAL for signal in passport.signals)
        ):
            raise TradeProposalError(f"{isin}: missing rating or critical credit signal")
        band = _worst_band(passport.current_ratings)
        market = record.moex.market
        yield_percent = record.comparable_effective_yield_percent
        if market is None or yield_percent is None or market.duration_days is None:
            raise TradeProposalError(f"{isin}: requested issue market evidence unavailable")
        instrument = by_isin[isin]
        buy = next(item for item in buys if item.isin == isin)
        candidates.append(
            NewBondManagerDecision(
                ticker=isin,
                isin=isin,
                name=instrument.display_name,
                emitter_id=record.moex.facts.emitter_id,
                emitter_name=passport.emitter_name,
                current_issuer_share_of_bonds=sum(
                    (
                        x.market_value_rub
                        for x in report.decisions
                        if x.emitter_id == record.moex.facts.emitter_id
                    ),
                    Decimal("0"),
                )
                / report.bond_value_rub
                if report.bond_value_rub
                else Decimal("0"),
                broad_rating_band=band,
                stress_loss_fraction=manager_policy.stress_loss_fraction(band),
                comparable_yield_percent=yield_percent,
                duration_days=market.duration_days,
                estimated_lot_cost_rub=record.position.market_value_rub,
                reference_buy_price_percent=buy.limit_price,
                turnover_today_rub=market.turnover_today_rub or Decimal("0"),
                ranking_score=Decimal("0"),
                recommended_add_rub=Decimal("0"),
                reasons=("owner-selected issue; live issuer and credit evidence checked",),
                bcs_availability_verified=False,
                moex_security_url=record.moex.facts.source_url,
                moex_market_url=market.source_url,
                list_level=record.moex.facts.list_level or 3,
            )
        )
    report = replace(report, new_bond_candidates=tuple(candidates))
    cash = dict(session.cash_by_settlement_term_rub).get("T1")
    if cash is None:
        raise TradeProposalError("BCS did not return settlement cash T1")
    proposal = ExactTradeProposalBuilder(
        client=bcs,
        investment_policy=investment_policy,
        proposal_policy=TradeProposalPolicy.from_toml(policy_file),
        manager_policy=manager_policy,
    ).build_manager_actions(
        report=report,
        snapshot=snapshot,
        access_token=session.access_token,
        actions=tuple((item.isin, Side.BUY) for item in buys),
        available_cash_rub=cash,
        requested_buys=buys,
    )
    total = sum((item.estimated_cash_rub for item in proposal.orders), Decimal("0"))
    fee_buffer = total * FEE_RESERVE  # Reserve estimate, not an asserted broker tariff.
    if total + fee_buffer > cash:
        raise TradeProposalError("cash does not cover purchases plus the 0.1% fee reserve")
    if datetime.now(UTC) >= request_expires:
        raise TradeProposalError("owner purchase request expired during preparation")
    proposal = replace(
        proposal,
        expires_at=min(proposal.expires_at, request_expires),
        orders=tuple(
            replace(order, order_valid_until=min(order.order_valid_until, request_expires))
            for order in proposal.orders
        ),
    )
    store.save_proposal(proposal)
    store._atomic_json(
        store.root / "requests" / f"{request_id}.json",
        {
            "request_digest": request_digest,
            "proposal_digest": proposal.digest,
            "previous_proposal_digest": None if prior is None else prior.digest,
        },
        exclusive=prior is None,
    )
    payload = proposal_as_dict(proposal)
    order_book_analysis = []
    for order in proposal.orders:
        try:
            book = bcs.fetch_order_book(
                session.access_token,
                ticker=order.ticker,
                class_code=order.class_code,
                depth=20,
            )
            order_book_analysis.append(
                summarize_order_book(
                    book,
                    side=order.side,
                    limit_price=order.limit_price,
                    requested_units=order.quantity_units,
                )
            )
        except (BcsApiError, ValueError, OSError) as error:
            order_book_analysis.append(
                {
                    "ticker": order.ticker,
                    "class_code": order.class_code,
                    "status": "UNAVAILABLE",
                    "error_type": type(error).__name__,
                }
            )
    payload.update(
        {
            "request_id": request_id,
            "available_cash_rub": str(cash),
            "estimated_fee_reserve_rub": str(fee_buffer),
            "remaining_cash_rub": str(cash - total),
            "market_evidence": [
                {
                    "isin": item.isin,
                    "broker_eligibility_check_required": not item.available_for_unqualified,
                }
                for item in instruments
            ],
            "order_book_analysis": order_book_analysis,
        }
    )
    if fund_buy:
        payload["remaining_after_fee_reserve_rub"] = str(cash - total - fee_buffer)
        payload["review_markdown"] = render_order_review(payload)
    return payload
