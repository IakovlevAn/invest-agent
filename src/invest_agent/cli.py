"""Local tools invoked by Codex. They are not a separate user interface."""

from __future__ import annotations

import argparse
import json
import sys
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from decimal import ROUND_FLOOR, Decimal
from pathlib import Path

from invest_agent.approval import ApprovalViolation
from invest_agent.asset_dynamics import PortfolioAssetDynamicsAnalyzer
from invest_agent.audit import PortfolioAuditor, render_audit_json, render_audit_text
from invest_agent.bond_report import (
    BondPortfolioEnricher,
    market_yield,
    render_bond_report_json,
    render_bond_report_text,
)
from invest_agent.broker_checks import BcsTradeVerifier
from invest_agent.brokers.bcs import MTSS_ISIN, BcsApiError, BcsReadClient
from invest_agent.brokers.bcs_trade import BcsTradeClient
from invest_agent.credit import (
    CreditAnalysisPolicy,
    CreditPortfolioAnalyzer,
    render_credit_report_json,
    render_credit_report_text,
)
from invest_agent.disclosure.interfax import EDisclosureClient
from invest_agent.disclosures import (
    DisclosurePolicy,
    DisclosurePortfolioAnalyzer,
    render_disclosure_report_json,
    render_disclosure_report_text,
)
from invest_agent.domain import Side
from invest_agent.executor import (
    ExactPackageExecutor,
    ExecutionViolation,
    LocalExecutionStore,
)
from invest_agent.financial.fns import GirboClient
from invest_agent.fundamentals import (
    FundamentalPolicy,
    FundamentalPortfolioAnalyzer,
    render_fundamental_report_json,
    render_fundamental_report_text,
)
from invest_agent.manager import (
    ManagerPolicy,
    PortfolioManager,
    render_manager_report_text,
)
from invest_agent.market.moex import MoexIssClient
from invest_agent.mtss_reduction import MtssSettlementReader, holding, reduction
from invest_agent.policy import InvestmentPolicy, PolicyViolation
from invest_agent.portfolio import (
    BcsPortfolioNormalizer,
    PortfolioContractError,
    bond_income_as_dict,
    render_portfolio_json,
    render_portfolio_text,
)
from invest_agent.rates import (
    BondRateModel,
    CbrKeyRateClient,
    CbrKeyRateError,
    RateScenarioPolicy,
)
from invest_agent.ratings.cbr import CbrRatingsClient
from invest_agent.reader import PortfolioReader
from invest_agent.risk_context import RiskReviewPolicy, collect_context
from invest_agent.secrets import (
    PrivateFileRefreshTokenStore,
    SecretStoreError,
)
from invest_agent.trade_proposal import (
    CodexConfirmationGate,
    ExactTradeProposalBuilder,
    LocalTradeGateStore,
    TradeProposalError,
    TradeProposalPolicy,
    proposal_as_dict,
)
from invest_agent.universe import BondCandidateScreener, BondUniversePolicy

PROJECT_ROOT = Path(__file__).resolve().parents[2]
LOCAL_ENV_FILE = PROJECT_ROOT / ".env"
TOKEN_FILE_ENV_KEY = "INVEST_AGENT_TOKEN_FILE"
TRADE_TOKEN_FILE_ENV_KEY = "INVEST_AGENT_TRADE_TOKEN_FILE"
POLICY_FILE = PROJECT_ROOT / "config" / "investment_policy.toml"
TRADE_GATE_ROOT = PROJECT_ROOT / ".local" / "state" / "trade-gate"
TRADE_EXECUTION_ROOT = TRADE_GATE_ROOT / "executions"


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="invest-agent")
    commands = parser.add_subparsers(dest="command", required=True)

    commands.add_parser("daily-capture", help="Collect one private daily recommendation")
    history = commands.add_parser(
        "history-report", help="Build private chart series from saved JSON without broker access"
    )
    history.add_argument("--input", type=Path, required=True)
    history.add_argument("--report", type=Path, help="Russian decision memo to include")
    history.add_argument("--decision", type=Path, help="Private dated hypothesis and reviews")

    portfolio = commands.add_parser("portfolio", help="Read and normalize the BCS portfolio")
    _add_read_options(portfolio)

    watch = commands.add_parser(
        "risk-watch", help="Read-only protective levels and cached public signals"
    )
    _add_read_options(watch)
    ack = commands.add_parser("risk-watch-ack", help="Acknowledge delivered monitor alerts locally")
    ack.add_argument("--checked-at", required=True)

    cash_terms = commands.add_parser(
        "cash-terms",
        help="Read RUB cash separately for each BCS settlement term",
    )
    _add_read_options(cash_terms)

    bond_income = commands.add_parser(
        "bond-income",
        help="Read current BCS bond cost basis, unrealized P&L and accrued income",
    )
    _add_read_options(bond_income)

    audit = commands.add_parser("audit", help="Run a deterministic point-in-time audit")
    _add_read_options(audit)

    bonds = commands.add_parser("bonds", help="Enrich portfolio bonds with MOEX ISS data")
    _add_read_options(bonds)

    credit = commands.add_parser(
        "credit",
        help="Build credit passports from MOEX and the Bank of Russia ratings repository",
    )
    _add_read_options(credit)

    fundamentals = commands.add_parser(
        "fundamentals",
        help="Build RAS and bond payment-schedule passports from FNS and MOEX",
    )
    _add_read_options(fundamentals)

    disclosures = commands.add_parser(
        "disclosures",
        help="Index consolidated and exact-issue issuer-filed disclosures",
    )
    _add_read_options(disclosures)

    recommend = commands.add_parser(
        "recommend",
        help="Build an approval-gated portfolio-manager recommendation",
    )
    _add_read_options(recommend)
    recommend.add_argument("--paper", action="store_true", help="Include virtual comparison")

    proposal = commands.add_parser(
        "proposal",
        help="Build and persist an exact BCS-verified list of limit orders",
    )
    _add_read_options(proposal)
    proposal.add_argument(
        "--orders-file",
        type=Path,
        help="Private owner-selected request: request_id and exact ISIN/unit/limit buys",
    )
    proposal.add_argument(
        "--question-turn-id",
        help="Bind a pending single-side proposal to the current Codex turn before display",
    )
    proposal.add_argument("--isin", help="Exact ISIN from the manager report")
    proposal.add_argument(
        "--preview-mtss",
        action="store_true",
        help="Reprice MTSS without replacing or approving a saved list",
    )
    proposal.add_argument(
        "--reduce-mtss",
        action="store_true",
        help="Prepare a separate partial MTSS sale toward the group concentration threshold",
    )
    proposal.add_argument("--side", choices=("BUY", "SELL"))
    proposal.add_argument(
        "--sale-floor",
        action="append",
        metavar="ISIN:UNITS:MIN_PRICE",
        help="Keep exact sale terms for all matching manager reductions",
    )
    proposal.add_argument(
        "--recommended-buys",
        action="store_true",
        help="Build an exact list from all funded buys in the freshly constrained report",
    )
    proposal.add_argument(
        "--action",
        action="append",
        help="Repeatable exact action in SIDE:ISIN form; cannot be mixed with --isin/--side",
    )
    proposal.add_argument(
        "--current-cash-only",
        action="store_true",
        help="Size buys only from current portfolio cash, excluding planned sale proceeds",
    )
    proposal.add_argument(
        "--settlement-term",
        choices=("T0", "T1", "T2"),
        default="T0",
        help="BCS cash settlement term used for buy sizing and exact cash checks",
    )
    proposal.add_argument(
        "--exclude-buy-isin",
        action="append",
        default=[],
        help="Exclude a stale or otherwise non-actionable buy ISIN before cash allocation",
    )

    question = commands.add_parser(
        "trade-question", help="Bind a direct trade question to the current Codex turn"
    )
    question.add_argument("--digest", required=True)
    question.add_argument("--turn-id", required=True)
    question.add_argument(
        "--redisplay",
        action="store_true",
        help="Register the same unapproved terms before showing them again in a new turn",
    )

    review = commands.add_parser(
        "review-reply", help="Verify adjacent live turns and return a read-only reply reference"
    )
    review.add_argument("--digest", required=True)
    confirm = commands.add_parser(
        "confirm",
        help="Record an explicit semantic Codex confirmation without sending an order",
    )
    confirm.add_argument("--digest", required=True, help="Full SHA-256 proposal digest")
    confirmation_input = confirm.add_mutually_exclusive_group(required=True)
    confirmation_input.add_argument("--user-confirmation")
    confirmation_input.add_argument("--confirmation-file", type=Path)
    confirmation_input.add_argument(
        "--reply-context",
        action="store_true",
        help="Read adjacent live turns and the matching Codex interpretation from stdin",
    )
    confirm.add_argument("--format", choices=("text", "json"), default="text")

    cancel_request = commands.add_parser(
        "cancel-request",
        help="Revoke a local purchase instruction without broker operations",
    )
    cancel_request.add_argument("--orders-file", type=Path, required=True)
    cancel_request.add_argument("--reason", required=True)

    token_check = commands.add_parser(
        "trade-token-check",
        help="Validate and rotate the isolated BCS trading token without an order request",
    )
    token_check.add_argument("--format", choices=("text", "json"), default="text")
    token_check.add_argument("--token-file", type=Path)

    execute = commands.add_parser(
        "execute",
        help="Execute only a persisted exact order list with its Codex approval receipt",
    )
    execute.add_argument("--digest", required=True, help="Full SHA-256 proposal digest")
    execute.add_argument("--format", choices=("text", "json"), default="text")

    execution_status = commands.add_parser(
        "execution-status",
        help="Read the local safe execution journal without broker access",
    )
    execution_status.add_argument("--digest", required=True)
    execution_status.add_argument("--format", choices=("text", "json"), default="text")

    reconcile = commands.add_parser(
        "reconcile",
        help="Refresh or cancel already-submitted orders without creating new ones",
    )
    reconcile.add_argument("--digest", required=True)
    reconcile.add_argument("--format", choices=("text", "json"), default="text")
    return parser


def _add_read_options(command: argparse.ArgumentParser) -> None:
    command.add_argument("--format", choices=("text", "json"), default="text")
    command.add_argument(
        "--token-file",
        type=Path,
        help="Private mode-600 refresh-token file; defaults to INVEST_AGENT_TOKEN_FILE in .env",
    )


def _include_trade_question(payload, turn_id):
    """Keep preparation and optional question binding together. Never approve here."""
    if turn_id is None or payload.get("state") != "PENDING_EXPLICIT_CONFIRMATION":
        return
    from invest_agent.trade_dialog import register_question

    store = LocalTradeGateStore(TRADE_GATE_ROOT)
    proposal = store.load_proposal(payload["proposal_digest"])
    question = register_question(store, proposal, turn_id=turn_id, now=datetime.now(UTC))
    payload.pop("confirmation_examples", None)
    payload["confirmation_mode"] = "CODEX_REPLY"
    payload["trade_question"] = question
    if payload.get("review_markdown"):
        payload["review_markdown"] = payload["review_markdown"].rstrip() + "\n\n" + question


def _mtss_review(session, client, turn_id, *, preview=False):
    """Recheck the bond inventory and concentration without screening new purchases."""
    snapshot = session.snapshot
    gate = LocalTradeGateStore(TRADE_GATE_ROOT)
    if not preview and gate.active_unapproved_digests(now=datetime.now(UTC)):
        raise TradeProposalError("another proposal is pending")
    policy = InvestmentPolicy.from_toml(POLICY_FILE)
    manager_policy = ManagerPolicy.from_toml(POLICY_FILE)
    bonds = BondPortfolioEnricher(MoexIssClient()).enrich(snapshot)
    credit = CreditPortfolioAnalyzer(
        CbrRatingsClient(),
        CreditAnalysisPolicy.from_toml(POLICY_FILE),
    ).analyze(bonds)
    if bonds.failures or credit.failures:
        raise TradeProposalError("incomplete bond or credit review for MTSS")
    report = PortfolioManager(policy, manager_policy).recommend(
        PortfolioAuditor(policy).audit(snapshot),
        bonds,
        credit,
    )
    proposal = ExactTradeProposalBuilder(
        client=client,
        investment_policy=policy,
        manager_policy=manager_policy,
        proposal_policy=TradeProposalPolicy.from_toml(POLICY_FILE),
    ).build_manager_actions(
        report=report,
        snapshot=snapshot,
        access_token=session.access_token,
        actions=((MTSS_ISIN, Side.SELL),),
    )
    (order,) = proposal.orders
    units, before, after = reduction(
        snapshot,
        proposal.risk_inputs,
        order.limit_price,
        policy.position_concentration_warning_share,
    )
    if units != order.quantity_units:
        raise TradeProposalError("inconsistent stock reduction")
    if preview:
        return dict(
            state="PREVIEW_ONLY",
            orders_created=False,
            ticker=order.ticker,
            units=units,
            bid_rub=str(order.limit_price),
            group_share_before=str(before),
            group_share_after=str(after),
            review_markdown=f"Оценка MTSS по спросу {order.limit_price} ₽, "
            f"{units} шт. Сохранённый список не менялся.",
        )
    payload = proposal_as_dict(proposal)
    from invest_agent.order_review import render_order_review

    payload.update(
        remaining_units=int(holding(snapshot).quantity) - units,
        group_share_before=str(before),
        group_share_after=str(after),
        review_markdown=render_order_review(payload),
    )
    if gate.active_unapproved_digests(now=datetime.now(UTC)):
        raise TradeProposalError("another proposal is pending")
    gate.save_proposal(proposal)
    _include_trade_question(payload, turn_id)
    return payload


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    try:
        if args.command == "daily-capture":
            from invest_agent.daily_capture import capture_daily

            capture = capture_daily()
            print(json.dumps(capture, ensure_ascii=False))
            return 0 if capture["status"] == "captured" else 1
        if args.command == "risk-watch-ack":
            from invest_agent.risk_watch import acknowledge_watch

            print(json.dumps(acknowledge_watch(PROJECT_ROOT / ".local", args.checked_at)))
            return 0
        if args.command == "cancel-request":
            from invest_agent.requested_purchase import cancel_purchase_request

            result = cancel_purchase_request(
                args.orders_file,
                LocalTradeGateStore(TRADE_GATE_ROOT),
                reason=args.reason,
            )
            print(json.dumps(result, ensure_ascii=False, indent=2))
            return 0
        mtss = args.command == "proposal" and (args.reduce_mtss or args.preview_mtss)
        if mtss and args.preview_mtss and (args.question_turn_id or args.reduce_mtss):
            raise TradeProposalError("preview cannot create a proposal or a question")
        if mtss and any(
            (
                args.orders_file,
                args.isin,
                args.side,
                args.action,
                args.sale_floor,
                args.recommended_buys,
                args.exclude_buy_isin,
                args.current_cash_only,
                args.settlement_term != "T0",
            )
        ):
            raise TradeProposalError("MTSS review cannot be combined with other actions")
        if args.command == "proposal" and args.orders_file:
            if any(
                (
                    args.isin,
                    args.side,
                    args.action,
                    args.sale_floor,
                    args.recommended_buys,
                    args.exclude_buy_isin,
                )
            ):
                raise TradeProposalError("--orders-file cannot be combined with manager actions")
            from invest_agent.requested_purchase import saved_purchase_status

            payload = saved_purchase_status(
                args.orders_file,
                LocalTradeGateStore(TRADE_GATE_ROOT),
            )
            if payload is not None:
                _include_trade_question(payload, args.question_turn_id)
                print(json.dumps(payload, ensure_ascii=False, indent=2))
                return 0
        if args.command == "history-report":
            from invest_agent.history import archive_input

            result = archive_input(
                args.input,
                PROJECT_ROOT / ".local" / "portfolio-history",
                now=datetime.now(UTC),
                report_md=args.report.read_text(encoding="utf-8") if args.report else "",
                decision=args.decision,
            )
            print(json.dumps(result, ensure_ascii=False, indent=2, default=str))
            return 0 if result["status"] == "success" else 2
        if args.command == "trade-token-check":
            token_file = args.token_file or _configured_path_from_local_env(
                LOCAL_ENV_FILE,
                TRADE_TOKEN_FILE_ENV_KEY,
                "торговому токену",
            )
            store = PrivateFileRefreshTokenStore(token_file)
            pair = BcsTradeClient().exchange_trade_refresh_token(store.get())
            store.set(pair.refresh_token)
            payload = {
                "status": "VALID",
                "authority": "BCS_TRADE",
                "access_expires_at": pair.access_token.expires_at.isoformat(),
                "refresh_expires_at": pair.refresh_expires_at.isoformat(),
                "order_requests_sent": 0,
            }
            if args.format == "json":
                print(json.dumps(payload, ensure_ascii=False, indent=2))
            else:
                print(
                    "Торговый токен БКС действителен "
                    "и безопасно ротирован.\n"
                    f"Access действует до: {payload['access_expires_at']}\n"
                    f"Refresh действует до: {payload['refresh_expires_at']}\n"
                    "Заявки в БКС не отправлялись."
                )
            return 0
        if args.command == "execution-status":
            report = LocalExecutionStore(TRADE_EXECUTION_ROOT).report(args.digest)
            if args.format == "json":
                print(json.dumps(report.as_dict(), ensure_ascii=False, indent=2))
            else:
                print(
                    f"Исполнение списка заявок {report.proposal_digest}: {report.state}\n"
                    f"Последнее обновление: {report.updated_at.isoformat()}"
                )
            return 0
        if args.command == "execute":
            executor = _package_executor()
            report = executor.execute(args.digest)
            if args.format == "json":
                print(json.dumps(report.as_dict(), ensure_ascii=False, indent=2))
            else:
                print(
                    f"Исполнение точного списка заявок: {report.state}\n"
                    f"Digest: {report.proposal_digest}\n"
                    f"Последнее обновление: {report.updated_at.isoformat()}"
                )
            return 0
        if args.command == "reconcile":
            report = _package_executor().reconcile(args.digest)
            if args.format == "json":
                print(json.dumps(report.as_dict(), ensure_ascii=False, indent=2))
            else:
                print(
                    f"Сверка точного списка заявок: {report.state}\n"
                    f"Digest: {report.proposal_digest}\n"
                    f"Последнее обновление: {report.updated_at.isoformat()}"
                )
            return 0
        if args.command == "trade-question":
            from invest_agent.trade_dialog import register_question

            store = LocalTradeGateStore(TRADE_GATE_ROOT)
            proposal = store.load_proposal(args.digest)
            print(
                register_question(
                    store,
                    proposal,
                    turn_id=args.turn_id,
                    now=datetime.now(UTC),
                    redisplay=args.redisplay,
                )
            )
            return 0
        if args.command == "review-reply":
            from invest_agent.trade_dialog import review_reply

            store = LocalTradeGateStore(TRADE_GATE_ROOT)
            proposal = store.load_proposal(args.digest)
            reference = review_reply(store, proposal, json.load(sys.stdin), datetime.now(UTC))
            print(json.dumps(reference, ensure_ascii=False))
            return 0
        if args.command == "confirm":
            proposal_policy = TradeProposalPolicy.from_toml(POLICY_FILE)
            receipt = CodexConfirmationGate(
                store=LocalTradeGateStore(TRADE_GATE_ROOT),
                approval_ttl_seconds=proposal_policy.proposal_ttl_seconds,
            ).confirm_semantic(
                proposal_digest=args.digest,
                user_message=(
                    args.confirmation_file.read_text(encoding="utf-8")
                    if args.confirmation_file
                    else args.user_confirmation
                ),
                reply_context=json.load(sys.stdin) if args.reply_context else None,
            )
            if args.format == "json":
                print(json.dumps(receipt.as_dict(), ensure_ascii=False, indent=2))
            else:
                print(
                    "Точный список заявок подтверждён в Codex.\n"
                    f"Digest: {receipt.approval.proposal_digest}\n"
                    "Подтверждение действует до: "
                    f"{receipt.approval.expires_at.isoformat()}\n"
                    "Заявки в БКС не отправлены: "
                    "исполнитель запускается Codex только "
                    "для этого digest."
                )
            return 0
        if args.command in {
            "risk-watch",
            "portfolio",
            "cash-terms",
            "bond-income",
            "audit",
            "bonds",
            "credit",
            "fundamentals",
            "disclosures",
            "recommend",
            "proposal",
        }:
            token_file = args.token_file or _token_file_from_local_env(LOCAL_ENV_FILE)
            bcs = BcsReadClient()
            session = PortfolioReader(
                client=bcs,
                token_store=PrivateFileRefreshTokenStore(token_file),
                normalizer=MtssSettlementReader() if mtss else BcsPortfolioNormalizer(),
                is_iis=True,
            ).refresh_session()
            snapshot = session.snapshot
        if mtss:
            result = _mtss_review(session, bcs, args.question_turn_id, preview=args.preview_mtss)
            print(
                json.dumps(result, ensure_ascii=False, indent=2)
                if args.format == "json"
                else result["review_markdown"]
            )
            return 0
        if args.command == "risk-watch":
            from invest_agent.risk_watch import run_watch

            result = run_watch(session, bcs, POLICY_FILE, PROJECT_ROOT / ".local")
            print(json.dumps(result, ensure_ascii=False, indent=2))
            return 0 if result["status"] == "OK" else 2
        if args.command == "proposal" and args.orders_file:
            from invest_agent.requested_purchase import build_requested_purchase

            payload = build_requested_purchase(
                path=args.orders_file,
                session=session,
                bcs=bcs,
                policy_file=POLICY_FILE,
                store=LocalTradeGateStore(TRADE_GATE_ROOT),
            )
            _include_trade_question(payload, args.question_turn_id)
            print(json.dumps(payload, ensure_ascii=False, indent=2))
            return 0
        if args.command == "cash-terms":
            payload = {
                "as_of": snapshot.as_of.isoformat(),
                "selected_t0_cash_rub": str(snapshot.cash_rub),
                "cash_by_settlement_term_rub": {
                    term: str(value) for term, value in session.cash_by_settlement_term_rub
                },
            }
            if args.format == "json":
                print(json.dumps(payload, ensure_ascii=False, indent=2))
            else:
                lines = [
                    f"Снимок: {payload['as_of']}",
                    f"T0: {payload['selected_t0_cash_rub']} ₽",
                ]
                lines.extend(
                    f"{term}: {value} ₽"
                    for term, value in payload["cash_by_settlement_term_rub"].items()
                )
                print("\n".join(lines))
            return 0
        if args.command == "bond-income":
            payload = bond_income_as_dict(session.bond_income_summary)
            if args.format == "json":
                print(json.dumps(payload, ensure_ascii=False, indent=2))
            else:
                print(
                    "Облигации БКС:\n"
                    f"Стоимость: {payload['current_value_rub']} ₽\n"
                    f"Себестоимость: {payload['cost_basis_rub']} ₽\n"
                    f"Нереализованный P&L: {payload['unrealized_pl_rub']} ₽ "
                    f"({payload['unrealized_return_percent']}%)\n"
                    f"НКД: {payload['accrued_income_rub']} ₽"
                )
            return 0
        if args.command == "portfolio":
            renderer = render_portfolio_json if args.format == "json" else render_portfolio_text
            print(renderer(snapshot))
            return 0
        if args.command == "audit":
            audit = PortfolioAuditor(InvestmentPolicy.from_toml(POLICY_FILE)).audit(snapshot)
            renderer = render_audit_json if args.format == "json" else render_audit_text
            print(renderer(audit))
            return 0
        if args.command == "bonds":
            report = BondPortfolioEnricher(MoexIssClient()).enrich(snapshot)
            renderer = render_bond_report_json if args.format == "json" else render_bond_report_text
            print(renderer(report))
            return 0
        if args.command == "credit":
            bonds = BondPortfolioEnricher(MoexIssClient()).enrich(snapshot)
            report = CreditPortfolioAnalyzer(
                CbrRatingsClient(),
                CreditAnalysisPolicy.from_toml(POLICY_FILE),
            ).analyze(bonds)
            renderer = (
                render_credit_report_json if args.format == "json" else render_credit_report_text
            )
            print(renderer(report))
            return 0
        if args.command == "fundamentals":
            moex = MoexIssClient()
            bonds = BondPortfolioEnricher(moex).enrich(snapshot)
            report = FundamentalPortfolioAnalyzer(
                GirboClient(),
                moex,
                FundamentalPolicy.from_toml(POLICY_FILE),
            ).analyze(bonds)
            renderer = (
                render_fundamental_report_json
                if args.format == "json"
                else render_fundamental_report_text
            )
            print(renderer(report))
            return 0
        if args.command == "disclosures":
            bonds = BondPortfolioEnricher(MoexIssClient()).enrich(snapshot)
            report = DisclosurePortfolioAnalyzer(
                EDisclosureClient(),
                DisclosurePolicy.from_toml(POLICY_FILE),
            ).analyze(bonds)
            renderer = (
                render_disclosure_report_json
                if args.format == "json"
                else render_disclosure_report_text
            )
            print(renderer(report))
            return 0
        if args.command in {"recommend", "proposal"}:
            (investment_policy, audit, bonds, manager, report, dynamics, context) = (
                _build_manager_report(
                    snapshot,
                    research_if_empty=args.command == "recommend",
                    buy_availability=lambda isins: _bcs_buy_available_isins(
                        bcs,
                        session.access_token,
                        isins,
                    ),
                )
            )
            from invest_agent.risk_watch import protective_inputs

            protection = protective_inputs(
                snapshot,
                bcs,
                session.access_token,
                bonds,
                dynamics,
                POLICY_FILE,
                PROJECT_ROOT / ".local",
            )
            from invest_agent.protection import merge_protective_context

            context = merge_protective_context(context, protection)
            report = manager.apply_contextual_risk(
                report, audit, bonds, context, advisory_only=args.command == "recommend"
            )
            if args.command == "proposal":
                cash_by_term = dict(session.cash_by_settlement_term_rub)
                proposal_cash_rub = cash_by_term.get(args.settlement_term)
                if proposal_cash_rub is None:
                    raise TradeProposalError(
                        f"BCS portfolio has no RUB cash for {args.settlement_term}"
                    )
                report, _ = _apply_bcs_manager_constraints(
                    manager,
                    report,
                    audit,
                    bonds,
                    bcs,
                    session.access_token,
                    include_planned_sale_proceeds=not args.current_cash_only,
                    cash_override_rub=proposal_cash_rub,
                    maximum_buy_quote_age_seconds=TradeProposalPolicy.from_toml(
                        POLICY_FILE
                    ).maximum_quote_age_seconds,
                    context=context,
                    excluded_buy_isins={
                        isin.strip().upper() for isin in args.exclude_buy_isin if isin.strip()
                    },
                )
                actions = _selected_manager_actions(args, report)
                proposal = ExactTradeProposalBuilder(
                    client=bcs,
                    investment_policy=investment_policy,
                    proposal_policy=TradeProposalPolicy.from_toml(POLICY_FILE),
                    manager_policy=ManagerPolicy.from_toml(POLICY_FILE),
                ).build_manager_actions(
                    report=report,
                    snapshot=snapshot,
                    access_token=session.access_token,
                    actions=actions,
                    available_cash_rub=proposal_cash_rub,
                    sale_floors=_sale_floors(args.sale_floor),
                )
                payload = proposal_as_dict(proposal)
                payload["user_facing_name"] = "список заявок"
                payload["manager_actions"] = {
                    "existing": [
                        {
                            "isin": decision.isin,
                            "action": decision.action.value,
                            "recommended_add_rub": format(
                                decision.recommended_add_rub,
                                "f",
                            ),
                            "recommended_reduce_rub": format(
                                decision.recommended_reduce_rub,
                                "f",
                            ),
                        }
                        for decision in report.decisions
                        if decision.recommended_add_rub > 0 or decision.recommended_reduce_rub > 0
                    ],
                    "new": [
                        {
                            "isin": candidate.isin,
                            "recommended_add_rub": format(
                                candidate.recommended_add_rub,
                                "f",
                            ),
                            "estimated_lot_cost_rub": format(
                                candidate.estimated_lot_cost_rub,
                                "f",
                            ),
                        }
                        for candidate in report.new_bond_candidates
                        if candidate.recommended_add_rub > 0
                    ],
                }
                payload["buy_bond_details"] = _buy_bond_details(proposal)
                payload["available_cash_rub"] = format(proposal_cash_rub, "f")
                payload["remaining_cash_rub"] = format(
                    proposal_cash_rub
                    - sum(
                        (
                            order.estimated_cash_rub
                            for order in proposal.orders
                            if order.side is Side.BUY
                        ),
                        Decimal("0"),
                    ),
                    "f",
                )
                from invest_agent.order_review import render_order_review

                public_payload = _public_order_list_payload(payload)
                review = render_order_review(public_payload)
                public_payload["review_markdown"] = review
                gate = LocalTradeGateStore(TRADE_GATE_ROOT)
                gate.save_proposal(proposal)
                gate._atomic_json(gate.pending / f"{proposal.digest}-review.json", public_payload)
                _include_trade_question(payload, args.question_turn_id)
                if "trade_question" in payload:
                    public_payload["trade_question"] = payload["trade_question"]
                    review += "\n\n" + payload["trade_question"]
                    public_payload["review_markdown"] = review
                if args.format == "json":
                    print(
                        json.dumps(
                            public_payload,
                            ensure_ascii=False,
                            indent=2,
                        )
                    )
                else:
                    print(review)
                return 0

            try:
                checks_complete = True
                indications = []
                report, checks = _apply_bcs_manager_constraints(
                    manager,
                    report,
                    audit,
                    bonds,
                    bcs,
                    session.access_token,
                    context=context,
                    indications=indications,
                    advisory_only=True,
                    include_planned_sale_proceeds=False,
                    settlement_cash=dict(session.cash_by_settlement_term_rub),
                    maximum_buy_quote_age_seconds=TradeProposalPolicy.from_toml(
                        POLICY_FILE
                    ).maximum_quote_age_seconds,
                )
            except BcsApiError as error:
                checks_complete = False
                checks = ()
                report = replace(
                    report,
                    data_failures=tuple(sorted({*report.data_failures, str(error)})),
                )
            payload = report.as_dict()
            from invest_agent.opportunities import review_opportunities

            payload["opportunity_review"] = review_opportunities(
                report,
                indications if checks_complete else (),
                dict(session.cash_by_settlement_term_rub),
                investment_policy,
                ManagerPolicy.from_toml(POLICY_FILE),
                now=datetime.now(UTC),
                max_age=TradeProposalPolicy.from_toml(POLICY_FILE).maximum_quote_age_seconds,
            )
            payload["public_signals"] = _public_signal_report(bonds)
            payload["bcs_trade_checks"] = [check.as_dict() for check in checks]
            payload["bond_income"] = bond_income_as_dict(session.bond_income_summary)
            payload["asset_dynamics"] = dynamics.as_dict()
            try:
                rate_report = BondRateModel(RateScenarioPolicy.from_toml(POLICY_FILE)).analyze(
                    bonds, CbrKeyRateClient().fetch()
                )
                payload["rate_model"] = rate_report.as_dict()
                payload["bond_income"]["forward_market_estimate"] = _forward_bond_income(
                    report, rate_report
                )
            except CbrKeyRateError as error:
                rate_report = None
                payload["rate_model"] = {"status": "UNAVAILABLE", "error": str(error)}
                payload["data_failures"].append(str(error))
            payload["data_failures"] = sorted(set(payload["data_failures"]))
            if args.paper:
                from invest_agent.paper import daily_paper

                balances = dict(session.cash_by_settlement_term_rub)
                capital = min(report.cash_rub, balances.get("T1", Decimal(0)))
                capital -= ManagerPolicy.from_toml(POLICY_FILE).minimum_cash_reserve_rub
                try:
                    payload["paper"] = daily_paper(
                        payload,
                        report,
                        bonds,
                        indications if checks_complete else (),
                        bcs,
                        session.access_token,
                        capital,
                        PROJECT_ROOT / ".local" / "portfolio-history",
                        TradeProposalPolicy.from_toml(POLICY_FILE).maximum_quote_age_seconds,
                    )
                except (ValueError, KeyError, TypeError, ArithmeticError, AttributeError, OSError):
                    # Preserve the analytical snapshot. Never silently reset a broken journal.
                    payload["paper"] = {"status": "unavailable", "reason": "paper_input_or_history"}
            payload["trade_gate"].update(
                {
                    "bcs_catalog_checks_complete": checks_complete,
                    "exact_package_command_available": True,
                    "codex_confirmation_available": True,
                    "broker_executor_available": True,
                }
            )
            if args.format == "json":
                print(json.dumps(payload, ensure_ascii=False, indent=2))
            else:
                additions = _render_recommendation_additions(
                    checks,
                    rate_report,
                    checks_complete=checks_complete,
                )
                print(render_manager_report_text(report) + additions)
            return 0
    except (
        ApprovalViolation,
        BcsApiError,
        CbrKeyRateError,
        ExecutionViolation,
        PortfolioContractError,
        PolicyViolation,
        SecretStoreError,
        TradeProposalError,
    ) as error:
        print(f"Ошибка: {error}", file=sys.stderr)
        return 2
    except (OSError, ValueError):
        # State/network parsing failures may include sensitive source values.
        print(
            "Ошибка проверки данных или локального состояния; защита не подтверждена",
            file=sys.stderr,
        )
        return 2
    raise AssertionError("unreachable command")


def _token_file_from_local_env(env_file: Path) -> Path:
    return _configured_path_from_local_env(
        env_file,
        TOKEN_FILE_ENV_KEY,
        "read-only токену",
    )


def _package_executor() -> ExactPackageExecutor:
    return ExactPackageExecutor(
        gate_store=LocalTradeGateStore(TRADE_GATE_ROOT),
        execution_store=LocalExecutionStore(TRADE_EXECUTION_ROOT),
        read_client=BcsReadClient(),
        trade_client=BcsTradeClient(),
        read_token_store=PrivateFileRefreshTokenStore(
            _configured_path_from_local_env(
                LOCAL_ENV_FILE,
                TOKEN_FILE_ENV_KEY,
                "read-only токену",
            )
        ),
        trade_token_store=PrivateFileRefreshTokenStore(
            _configured_path_from_local_env(
                LOCAL_ENV_FILE,
                TRADE_TOKEN_FILE_ENV_KEY,
                "торговому токену",
            )
        ),
        normalizer=BcsPortfolioNormalizer(),
        investment_policy=InvestmentPolicy.from_toml(POLICY_FILE),
        proposal_policy=TradeProposalPolicy.from_toml(POLICY_FILE),
    )


def _configured_path_from_local_env(
    env_file: Path,
    key_name: str,
    token_label: str,
) -> Path:
    try:
        lines = env_file.read_text(encoding="utf-8").splitlines()
    except OSError as error:
        raise SecretStoreError(f"Локальный .env с путём к {token_label} не найден") from error

    configured: list[str] = []
    for line in lines:
        stripped = line.strip()
        if not stripped or stripped.startswith("#"):
            continue
        key, separator, value = stripped.partition("=")
        if separator and key.strip() == key_name:
            configured.append(value.strip().strip('"').strip("'"))
    if len(configured) != 1 or not configured[0]:
        raise SecretStoreError(f"В .env должен быть ровно один {key_name}")

    path = Path(configured[0]).expanduser()
    return path if path.is_absolute() else PROJECT_ROOT / path


def _selected_manager_actions(args, report) -> tuple[tuple[str, Side], ...]:
    if not args.recommended_buys:
        actions = _parse_exact_actions(args)
        if any(isin == MTSS_ISIN for isin, _ in actions):
            raise TradeProposalError("use the separate MTSS concentration review")
        return actions
    if args.action or args.isin or args.side:
        raise TradeProposalError("--recommended-buys cannot be mixed with explicit actions")
    if not args.current_cash_only:
        raise TradeProposalError("--recommended-buys requires --current-cash-only")
    if report.data_failures:
        raise TradeProposalError("source failures require review before selecting purchases")
    actions = tuple(
        (item.isin, Side.BUY)
        for item in (*report.decisions, *report.new_bond_candidates)
        if item.recommended_add_rub > 0
    )
    if not actions:
        raise TradeProposalError("fresh recommendation has no funded purchases")
    return actions


def _sale_floors(entries):
    if not entries:
        return None
    result = {}
    for entry in entries:
        try:
            isin, units, price = entry.split(":")
            isin = isin.strip().upper()
            if not isin or isin in result:
                raise ValueError
            result[isin] = (int(units), Decimal(price))
        except (ValueError, ArithmeticError) as error:
            raise TradeProposalError("expected unique ISIN:UNITS:MIN_PRICE") from error
    return result


def _parse_exact_actions(args) -> tuple[tuple[str, Side], ...]:
    raw_actions = args.action or []
    if raw_actions and (args.isin is not None or args.side is not None):
        raise TradeProposalError("--action cannot be mixed with --isin or --side")
    if raw_actions:
        parsed: list[tuple[str, Side]] = []
        for raw in raw_actions:
            side_text, separator, isin = raw.partition(":")
            if not separator or not isin.strip():
                raise TradeProposalError("each --action must use SIDE:ISIN")
            try:
                side = Side(side_text.strip().upper())
            except ValueError as error:
                raise TradeProposalError("each --action side must be BUY or SELL") from error
            parsed.append((isin.strip().upper(), side))
        return tuple(parsed)
    if args.isin is None or args.side is None:
        raise TradeProposalError("proposal requires --action or both --isin and --side")
    return ((args.isin.strip().upper(), Side(args.side)),)


def _build_manager_report(snapshot, *, buy_availability=None, research_if_empty=False):
    investment_policy = InvestmentPolicy.from_toml(POLICY_FILE)
    audit = PortfolioAuditor(investment_policy).audit(snapshot)
    moex = MoexIssClient()
    ratings = CbrRatingsClient()
    credit_policy = CreditAnalysisPolicy.from_toml(POLICY_FILE)
    bonds = BondPortfolioEnricher(moex).enrich(snapshot)
    credit = CreditPortfolioAnalyzer(ratings, credit_policy).analyze(bonds)
    universe = BondCandidateScreener(
        moex,
        ratings,
        credit_policy,
        BondUniversePolicy.from_toml(POLICY_FILE),
        buy_availability=buy_availability,
    ).screen(snapshot, bonds, research_if_empty=research_if_empty)
    manager = PortfolioManager(
        investment_policy,
        ManagerPolicy.from_toml(POLICY_FILE),
    )
    report = manager.recommend(audit, bonds, credit, universe)
    dynamics = PortfolioAssetDynamicsAnalyzer(moex).analyze(snapshot, bonds)
    context = collect_context(
        moex,
        snapshot,
        bonds,
        credit,
        dynamics,
        RiskReviewPolicy.from_toml(POLICY_FILE),
        PROJECT_ROOT / ".local" / "state" / "risk-review.json",
    )
    report = manager.apply_contextual_risk(report, audit, bonds, context)
    return investment_policy, audit, bonds, manager, report, dynamics, context


def _public_signal_report(bonds):
    from invest_agent.channel_watch import poll_channels

    try:
        return poll_channels(bonds, PROJECT_ROOT / ".local", now=datetime.now(UTC))
    except (OSError, ValueError):
        # Public commentary is optional context, never a blocker for portfolio facts.
        return {
            "checks": [{"status": "UNAVAILABLE"}],
            "new_signals": [],
            "recent_signals": [],
            "limitation": "Публичные сигналы недоступны; анализ БКС и рынка продолжается",
        }


def _apply_bcs_manager_constraints(
    manager,
    report,
    audit,
    bonds,
    bcs,
    access_token,
    *,
    include_planned_sale_proceeds=True,
    cash_override_rub=None,
    excluded_buy_isins=None,
    maximum_buy_quote_age_seconds=None,
    context=None,
    indications=None,
    advisory_only=False,
    settlement_cash=None,
):
    verifier = BcsTradeVerifier(bcs)
    preliminary_checks = verifier.verify_manager_actions(
        report,
        access_token,
        include_unallocated_buys=True,
    )
    if indications is not None:
        indications.extend(preliminary_checks)
    excluded = set(excluded_buy_isins or ())
    funding = None
    if advisory_only:
        balances = settlement_cash or {}
        available = min(report.cash_rub, balances.get("T1", Decimal(0)))
        funding = max(Decimal(0), available) / Decimal("1.001")
        # Restrict the cash recommendation to verified, two-sided T+1 indications.
        # Keep the rest for analysis, without inventing tradable prices.
        excluded.update(
            c.isin
            for c in preliminary_checks
            if c.side is Side.BUY
            and (
                not c.class_code
                or not c.class_code.startswith("TQ")
                or c.blockers
                or not c.bid
                or not c.offer
                or not 0 < c.bid <= c.offer
                or _bcs_buy_lot_cost(c) is None
            )
        )
        frozen = {
            d.emitter_id
            for d in report.decisions
            if d.contextual_review and d.contextual_review["mode"] != "NORMAL"
        }
        excluded.update(c.isin for c in report.new_bond_candidates if c.emitter_id in frozen)
    observed_now = datetime.now(UTC)
    constrained = manager.apply_bcs_buy_availability(
        report,
        audit,
        bonds,
        {
            check.isin
            for check in preliminary_checks
            if check.side is Side.BUY
            and check.broker_catalog_available
            and (
                maximum_buy_quote_age_seconds is None
                or _fresh_buy_quote(
                    check, observed_now, maximum_buy_quote_age_seconds, use_receipt=advisory_only
                )
            )
        }
        - excluded,
        include_planned_sale_proceeds=include_planned_sale_proceeds,
        cash_override_rub=cash_override_rub,
        funding_limit_rub=funding,
        buy_lot_cost_rub={
            check.isin: lot_cost
            for check in preliminary_checks
            if check.side is Side.BUY and (lot_cost := _bcs_buy_lot_cost(check)) is not None
        },
    )
    if context is not None:
        constrained = manager.apply_contextual_risk(
            constrained,
            audit,
            bonds,
            context,
            advisory_only=advisory_only,
        )
    if advisory_only:
        # Retain paused candidates in the research output only, with zero sizing.
        verified = {
            c.isin for c in preliminary_checks if c.side is Side.BUY and c.broker_catalog_available
        }
        retained = {c.isin for c in constrained.new_bond_candidates}
        watch = tuple(
            replace(c, recommended_add_rub=Decimal(0), bcs_availability_verified=c.isin in verified)
            for c in report.new_bond_candidates
            if c.isin not in retained
        )
        constrained = replace(
            constrained,
            new_bond_candidates=constrained.new_bond_candidates + watch,
        )
    checks = verifier.verify_manager_actions(constrained, access_token)
    return constrained, checks


def _fresh_buy_quote(check, now, maximum_age_seconds, *, use_receipt=False):
    if not check.trading_is_open or not check.quote_observed_at:
        return False
    try:
        when = datetime.fromisoformat(check.quote_observed_at.replace("Z", "+00:00"))
        if not use_receipt:
            return -5 <= (now - when).total_seconds() <= maximum_age_seconds
        from zoneinfo import ZoneInfo

        receipt = getattr(check, "quote_received_at", None)
        received = datetime.fromisoformat(receipt) if receipt else when
        zone = ZoneInfo("Europe/Moscow")
        if (
            when.astimezone(zone).date() != now.astimezone(zone).date()
            or (when - received).total_seconds() > 5
            or (when - now).total_seconds() > 5
        ):
            return False
        age = (now - received).total_seconds()
    except (TypeError, ValueError):
        return False
    return -5 <= age <= maximum_age_seconds


def _bcs_buy_available_isins(bcs, access_token, isins) -> set[str]:
    available: set[str] = set()
    batch_size = 50
    for start in range(0, len(isins), batch_size):
        instruments = bcs.fetch_instruments_by_isins(
            access_token,
            tuple(isins[start : start + batch_size]),
        )
        available.update(
            instrument.isin
            for instrument in instruments
            if instrument.is_ruble_bond
            and not instrument.is_blocked
            and not instrument.is_qualified_only
            and instrument.available_for_unqualified
            and instrument.lot_size > 0
            and instrument.minimum_step > 0
        )
    return available


def _render_recommendation_additions(
    checks,
    rate_report,
    *,
    checks_complete: bool = True,
) -> str:
    lines = ["", "", "Проверка БКС:"]
    if not checks_complete:
        lines.append("- проверка недоступна; рекомендации нельзя считать исполнимыми")
    elif not checks:
        lines.append("- нет действий с положительной суммой для точной проверки")
    for check in checks:
        status = "доступен в справочнике" if check.broker_catalog_available else "заблокирован"
        line = (
            f"- {check.side.value} {check.isin}: {status}; "
            f"лот {check.lot_size or 'н/д'}; сессия "
            f"{'открыта' if check.trading_is_open else 'закрыта'}"
        )
        estimated = _estimate_bond_action(check)
        if estimated is not None:
            lots, units, price, cash = estimated
            quote_side = "offer" if check.side is Side.BUY else "bid"
            line += (
                f"; ориентир {units} шт. ({lots} лот.), {quote_side} "
                f"{price}% и грязная сумма {cash:,.0f} ₽"
            )
        lines.append(line)
    lines.extend(["", "Модель ставки:"])
    if rate_report is None:
        lines.append("- недоступна")
    else:
        lines.append(
            f"- ключевая ставка {rate_report.observation.value_percent}% "
            f"с {rate_report.observation.effective_date.isoformat()}"
        )
        for bond in rate_report.bonds:
            lines.append(f"- {bond.ticker}: {bond.model_type}")
    return "\n".join(lines)


def _estimate_bond_action(check) -> tuple[int, int, Decimal, Decimal] | None:
    price = check.offer if check.side is Side.BUY else check.bid
    if (
        price is None
        or check.face_value is None
        or check.accrued_interest is None
        or check.lot_size is None
        or check.lot_size <= 0
    ):
        return None
    dirty_unit_cost = check.face_value * price / Decimal("100") + check.accrued_interest
    if dirty_unit_cost <= 0:
        return None
    units_by_amount = int(
        (check.target_amount_rub / dirty_unit_cost).to_integral_value(rounding=ROUND_FLOOR)
    )
    lots = units_by_amount // check.lot_size
    if lots <= 0:
        return None
    units = lots * check.lot_size
    return lots, units, price, dirty_unit_cost * units


def _bcs_buy_lot_cost(check) -> Decimal | None:
    if (
        check.offer is None
        or check.face_value is None
        or check.accrued_interest is None
        or check.lot_size is None
        or check.lot_size <= 0
    ):
        return None
    dirty_unit_cost = check.face_value * check.offer / Decimal("100") + check.accrued_interest
    if dirty_unit_cost <= 0:
        return None
    return dirty_unit_cost * check.lot_size


def _buy_bond_details(proposal) -> list[dict[str, object]]:
    moex = MoexIssClient()
    details: list[dict[str, object]] = []
    for order in proposal.orders:
        if order.side is not Side.BUY:
            continue
        isin = order.instrument_uid.rsplit(":", 1)[-1]
        bond = moex.fetch_bond(isin)
        schedule = moex.fetch_bond_schedule(isin)
        indication, basis = market_yield(bond)
        market = bond.market
        today = schedule.fetched_at.date()
        coupons = [coupon for coupon in schedule.coupons if coupon.coupon_date >= today]
        amortizations = [item for item in schedule.amortizations if item.amortization_date >= today]
        next_coupon = coupons[0] if coupons else None
        coupon_window_end = today + timedelta(days=365)
        coupons_next_12m = [coupon for coupon in coupons if coupon.coupon_date <= coupon_window_end]
        amortizations_next_12m = [
            item for item in amortizations if item.amortization_date <= coupon_window_end
        ]
        coupon_per_unit = bond.facts.coupon_value
        if coupon_per_unit is None and next_coupon is not None:
            coupon_per_unit = next_coupon.value_rub or next_coupon.value
        frequency = bond.facts.coupon_frequency
        annual_coupon_per_unit = (
            None if coupon_per_unit is None or frequency is None else coupon_per_unit * frequency
        )
        face_value = bond.facts.face_value
        dirty_per_unit = order.estimated_cash_rub / Decimal(order.quantity_units)
        clean_per_unit = (
            None if face_value is None else face_value * order.limit_price / Decimal("100")
        )
        accrued_per_unit = None if clean_per_unit is None else dirty_per_unit - clean_per_unit
        details.append(
            {
                "isin": isin,
                "name": bond.facts.name,
                "quantity_units": order.quantity_units,
                "current_face_value_rub": _decimal_or_none(face_value),
                "clean_price_percent_of_face": format(order.limit_price, "f"),
                "clean_price_rub_per_unit": _decimal_or_none(clean_per_unit),
                "accrued_income_rub_per_unit": _decimal_or_none(accrued_per_unit),
                "dirty_price_rub_per_unit": format(dirty_per_unit, "f"),
                "dirty_purchase_cash_rub": format(order.estimated_cash_rub, "f"),
                "coupon_rate_percent": _decimal_or_none(bond.facts.coupon_percent),
                "coupon_rub_per_unit": _decimal_or_none(coupon_per_unit),
                "coupon_payments_per_year": frequency,
                "next_coupon_date": (
                    None if next_coupon is None else next_coupon.coupon_date.isoformat()
                ),
                "next_coupon_cash_for_order_rub": (
                    None
                    if coupon_per_unit is None
                    else format(
                        coupon_per_unit * order.quantity_units,
                        "f",
                    )
                ),
                "annual_coupon_cash_for_order_rub": (
                    None
                    if annual_coupon_per_unit is None
                    else format(
                        annual_coupon_per_unit * order.quantity_units,
                        "f",
                    )
                ),
                "scheduled_coupon_cash_next_12m_for_order_rub": format(
                    sum(
                        (
                            (coupon.value_rub or coupon.value or Decimal("0"))
                            * order.quantity_units
                            for coupon in coupons_next_12m
                        ),
                        Decimal("0"),
                    ),
                    "f",
                ),
                "scheduled_principal_cash_next_12m_for_order_rub": format(
                    sum(
                        (
                            (item.value_rub or item.value or Decimal("0")) * order.quantity_units
                            for item in amortizations_next_12m
                        ),
                        Decimal("0"),
                    ),
                    "f",
                ),
                "effective_yield_percent": _decimal_or_none(indication),
                "yield_basis": basis,
                "market_observed_at": (
                    None
                    if market is None or market.trade_moment is None
                    else market.trade_moment.isoformat()
                ),
                "fetched_at": bond.fetched_at.isoformat(),
                "duration_days": _decimal_or_none(None if market is None else market.duration_days),
                "maturity_date": (
                    None
                    if bond.facts.maturity_date is None
                    else bond.facts.maturity_date.isoformat()
                ),
                "offer_date": (
                    None if bond.facts.offer_date is None else bond.facts.offer_date.isoformat()
                ),
                "next_coupons": [
                    {
                        "date": coupon.coupon_date.isoformat(),
                        "rub_per_unit": _decimal_or_none(coupon.value_rub or coupon.value),
                    }
                    for coupon in coupons[:3]
                ],
                "next_amortizations": [
                    {
                        "date": item.amortization_date.isoformat(),
                        "rub_per_unit": _decimal_or_none(item.value_rub or item.value),
                        "percent_of_initial_face": _decimal_or_none(item.value_percent),
                    }
                    for item in amortizations[:3]
                ],
                "sources": {
                    "security": bond.facts.source_url,
                    "market": None if market is None else market.source_url,
                    "schedule": schedule.source_url,
                },
                "limitations": [
                    "Coupon schedule may change for floaters or after issuer actions.",
                    "Effective yield is annualized and assumes scheduled payments; "
                    "taxes, fees and reinvestment are excluded.",
                ],
            }
        )
    return details


def _decimal_or_none(value: Decimal | None) -> str | None:
    return None if value is None else format(value, "f")


def _public_order_list_payload(payload: dict[str, object]) -> dict[str, object]:
    hidden = {
        "proposal_id",
        "proposal_digest",
        "portfolio_snapshot_digest",
        "account_ref",
        "holdings_digest",
        "created_at",
        "expires_at",
        "confirmation_examples",
        "confirmation_mode",
        "broker_executor_available",
    }
    public = {key: value for key, value in payload.items() if key not in hidden}
    public["orders"] = [
        {
            key: value
            for key, value in order.items()
            if key not in {"quote_observed_at", "order_valid_until"}
        }
        for order in payload.get("orders", [])
    ]
    bond_details = {item["isin"]: item for item in payload.get("buy_bond_details", [])}
    for order in public["orders"]:
        isin = str(order.get("instrument_uid", "")).rsplit(":", 1)[-1]
        detail = bond_details.get(isin, {})
        order["expected_yield_percent"] = detail.get("effective_yield_percent")
        order["expected_yield_basis"] = detail.get("yield_basis") or (
            "MOEX market indication, annualized, gross; not guaranteed"
            if detail.get("effective_yield_percent") is not None
            else "unavailable"
        )
    public["state"] = "AWAITING_USER_DECISION"
    return public


def _forward_bond_income(report, rate_report) -> dict[str, object]:
    comparable_value = report.bond_value_rub * report.comparable_yield_coverage_share
    comparable_income = Decimal("0")
    if report.current_comparable_bond_yield_percent is not None:
        comparable_income = (
            comparable_value * report.current_comparable_bond_yield_percent / Decimal("100")
        )
    decision_values = {decision.isin: decision.market_value_rub for decision in report.decisions}
    scenarios: dict[str, dict[str, object]] = {}
    for sensitivity in rate_report.bonds:
        if sensitivity.model_type != "KEY_RATE_FLOATER":
            continue
        value = decision_values.get(sensitivity.isin, Decimal("0"))
        for scenario in sensitivity.scenarios:
            carry = scenario.projected_coupon_or_carry_percent
            if carry is None:
                continue
            bucket = scenarios.setdefault(
                scenario.code,
                {
                    "label": scenario.label,
                    "gross_annual_rub": comparable_income,
                },
            )
            bucket["gross_annual_rub"] = bucket["gross_annual_rub"] + value * carry / Decimal("100")
    normalized: dict[str, dict[str, str]] = {}
    for code, bucket in scenarios.items():
        gross = bucket["gross_annual_rub"]
        assert isinstance(gross, Decimal)
        normalized[code] = {
            "label": str(bucket["label"]),
            "gross_annual_rub": format(gross, "f"),
            "gross_annual_percent_of_bond_value": (
                "0"
                if report.bond_value_rub == 0
                else format(gross / report.bond_value_rub * Decimal("100"), "f")
            ),
        }
    return {
        "comparable_fixed_bond_value_rub": format(comparable_value, "f"),
        "comparable_fixed_gross_annual_rub": format(comparable_income, "f"),
        "scenarios": normalized,
        "limitations": [
            "Market yield and floater carry are forward-looking annualized estimates, "
            "not realized profit.",
            "Taxes, broker fees, defaults, calls, reinvestment "
            "and future spread changes are excluded.",
        ],
    }


if __name__ == "__main__":
    raise SystemExit(main())
