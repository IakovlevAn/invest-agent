from __future__ import annotations

import json
import tempfile
import unittest
from contextlib import redirect_stdout
from datetime import UTC, datetime, timedelta
from io import StringIO
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from test_requested_purchase import saved_request

from invest_agent.cli import (
    PROJECT_ROOT,
    _configured_path_from_local_env,
    _fresh_buy_quote,
    _parse_exact_actions,
    _public_order_list_payload,
    _public_signal_report,
    _selected_manager_actions,
    _token_file_from_local_env,
    build_parser,
    main,
)
from invest_agent.domain import Side
from invest_agent.executor import LocalExecutionStore
from invest_agent.secrets import SecretStoreError
from invest_agent.trade_proposal import CodexConfirmationGate, TradeProposalError


class LocalEnvTests(unittest.TestCase):
    def test_existing_purchase_status_needs_neither_credentials_nor_another_confirmation(self):
        with tempfile.TemporaryDirectory() as directory:
            now = datetime.now(UTC)
            path, store, package = saved_request(directory, now=now)
            receipt = CodexConfirmationGate(
                store=store,
                approval_ttl_seconds=600,
                now=lambda: now,
            ).confirm_semantic(proposal_digest=package.digest, user_message="Покупаем")
            with (
                patch("invest_agent.cli.TRADE_GATE_ROOT", store.root),
                patch("invest_agent.cli._token_file_from_local_env") as token,
                patch("invest_agent.cli.BcsReadClient") as broker,
                patch("invest_agent.cli._package_executor") as executor,
            ):
                for expected in (receipt.state, "RECONCILIATION_REQUIRED"):
                    stream = StringIO()
                    with redirect_stdout(stream):
                        code = main(["proposal", "--orders-file", str(path), "--format", "json"])
                    self.assertEqual(code, 0)
                    result = json.loads(stream.getvalue())
                    self.assertEqual(result["state"], expected)
                    self.assertTrue(result["approval_already_recorded"])
                    self.assertTrue(result["existing_request"])
                    self.assertNotIn("confirmation_examples", result)
                    if expected == receipt.state:
                        executions = LocalExecutionStore(store.root / "executions")
                        journal = executions.claim(package, receipt, now=now)
                        journal["state"] = "FAILED_PARTIAL"
                        journal["orders"][0]["state"] = "UNKNOWN_AT_BROKER"
                        executions.save(journal)
                token.assert_not_called()
                broker.assert_not_called()
                executor.assert_not_called()

    def test_daily_recommendation_includes_channels_without_blocking_broker_facts(self):
        with patch(
            "invest_agent.channel_watch.poll_channels",
            return_value={"checks": [], "new_signals": []},
        ) as poll:
            self.assertEqual(_public_signal_report(object())["new_signals"], [])
            poll.assert_called_once()
        with patch("invest_agent.channel_watch.poll_channels", side_effect=ValueError("bad state")):
            self.assertEqual(_public_signal_report(object())["checks"][0]["status"], "UNAVAILABLE")

    def test_each_public_order_includes_annual_yield_directly(self):
        result = _public_order_list_payload(
            {
                "orders": [{"instrument_uid": "BCS:TQCB:TEST", "side": "BUY"}],
                "buy_bond_details": [{"isin": "TEST", "effective_yield_percent": "18.28"}],
            }
        )
        self.assertEqual(result["orders"][0]["expected_yield_percent"], "18.28")
        missing = _public_order_list_payload({"orders": [{"instrument_uid": "BCS:TQCB:MISSING"}]})
        self.assertIsNone(missing["orders"][0]["expected_yield_percent"])
        self.assertEqual(missing["orders"][0]["expected_yield_basis"], "unavailable")

    def test_proposal_shortlist_excludes_stale_closed_and_future_quotes(self):
        now = datetime(2026, 9, 5, 14, tzinfo=UTC)
        check = SimpleNamespace(trading_is_open=True, quote_observed_at=now.isoformat())
        self.assertTrue(_fresh_buy_quote(check, now, 60))
        for offset in (-61, 6):
            check.quote_observed_at = (now + timedelta(seconds=offset)).isoformat()
            self.assertFalse(_fresh_buy_quote(check, now, 60))
        check.quote_observed_at = now.isoformat()
        check.trading_is_open = False
        self.assertFalse(_fresh_buy_quote(check, now, 60))

    def test_recommended_buys_selects_only_funded_purchases(self):
        args = build_parser().parse_args(["proposal", "--recommended-buys", "--current-cash-only"])
        report = SimpleNamespace(
            data_failures=(),
            decisions=(
                SimpleNamespace(isin="EXISTING", recommended_add_rub=10),
                SimpleNamespace(isin="SELL", recommended_add_rub=0),
            ),
            new_bond_candidates=(SimpleNamespace(isin="NEW", recommended_add_rub=20),),
        )
        self.assertEqual(
            _selected_manager_actions(args, report), (("EXISTING", Side.BUY), ("NEW", Side.BUY))
        )
        args.current_cash_only = False
        with self.assertRaises(TradeProposalError):
            _selected_manager_actions(args, report)
        args.current_cash_only = True
        args.action = ["SELL:SELL"]
        with self.assertRaises(TradeProposalError):
            _selected_manager_actions(args, report)
        args.action = []
        report.data_failures = ("missing source",)
        with self.assertRaises(TradeProposalError):
            _selected_manager_actions(args, report)

    def test_history_report_routes_without_reading_broker_credentials(self):
        with tempfile.TemporaryDirectory() as directory:
            source = Path(directory) / "recommendation.json"
            source.write_text("{}", encoding="utf-8")
            with (
                patch(
                    "invest_agent.history.record_recommendation", return_value={"status": "success"}
                ) as record,
                patch("invest_agent.cli._token_file_from_local_env") as token,
                patch("builtins.print"),
            ):
                self.assertEqual(main(["history-report", "--input", str(source)]), 0)
            record.assert_called_once()
            token.assert_not_called()

    def test_public_order_list_hides_internal_confirmation_metadata(self) -> None:
        public = _public_order_list_payload(
            {
                "proposal_id": "internal",
                "proposal_digest": "a" * 64,
                "expires_at": "2026-08-31T20:00:00+03:00",
                "confirmation_examples": ["Подтверждаю"],
                "orders": [
                    {
                        "ticker": "TEST",
                        "quote_observed_at": "hidden",
                        "order_valid_until": "hidden",
                        "limit_price": "100",
                    }
                ],
            }
        )

        self.assertNotIn("proposal_digest", public)
        self.assertNotIn("expires_at", public)
        self.assertNotIn("confirmation_examples", public)
        self.assertNotIn("quote_observed_at", public["orders"][0])
        self.assertEqual(public["orders"][0]["limit_price"], "100")

    def test_recommend_command_is_available(self) -> None:
        args = build_parser().parse_args(["recommend", "--format", "json"])

        self.assertEqual(args.command, "recommend")
        self.assertEqual(args.format, "json")

        cash_terms = build_parser().parse_args(["cash-terms", "--format", "json"])
        self.assertEqual(cash_terms.command, "cash-terms")
        bond_income = build_parser().parse_args(["bond-income", "--format", "json"])
        self.assertEqual(bond_income.command, "bond-income")

    def test_exact_proposal_and_confirmation_commands_are_available(self) -> None:
        proposal = build_parser().parse_args(
            [
                "proposal",
                "--isin",
                "RU000A000000",
                "--side",
                "BUY",
                "--current-cash-only",
                "--settlement-term",
                "T1",
                "--exclude-buy-isin",
                "RU000A000999",
            ]
        )
        confirmation = build_parser().parse_args(
            [
                "confirm",
                "--digest",
                "a" * 64,
                "--user-confirmation",
                "Подтверждаю выставление предложенных заявок",
            ]
        )

        self.assertEqual(proposal.side, "BUY")
        self.assertTrue(proposal.current_cash_only)
        self.assertEqual(proposal.settlement_term, "T1")
        self.assertEqual(proposal.exclude_buy_isin, ["RU000A000999"])
        self.assertEqual(confirmation.digest, "a" * 64)
        self.assertEqual(
            confirmation.user_confirmation,
            "Подтверждаю выставление предложенных заявок",
        )

        token_check = build_parser().parse_args(["trade-token-check"])
        execution = build_parser().parse_args(["execute", "--digest", "a" * 64])
        status = build_parser().parse_args(["execution-status", "--digest", "a" * 64])
        reconcile = build_parser().parse_args(["reconcile", "--digest", "a" * 64])
        self.assertEqual(token_check.command, "trade-token-check")
        self.assertEqual(execution.command, "execute")
        self.assertEqual(status.command, "execution-status")
        self.assertEqual(reconcile.command, "reconcile")

        basket = build_parser().parse_args(
            [
                "proposal",
                "--action",
                "SELL:RU000A000001",
                "--action",
                "BUY:RU000A000002",
            ]
        )
        self.assertEqual(
            _parse_exact_actions(basket),
            (
                ("RU000A000001", Side.SELL),
                ("RU000A000002", Side.BUY),
            ),
        )

    def test_reads_only_token_file_path(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            env_file = Path(directory) / ".env"
            env_file.write_text(
                "IGNORED=value\nINVEST_AGENT_TOKEN_FILE=.local/secrets/bcs-readonly-refresh-token\n"
            )

            path = _token_file_from_local_env(env_file)

            self.assertEqual(
                path,
                PROJECT_ROOT / ".local" / "secrets" / "bcs-readonly-refresh-token",
            )

    def test_rejects_missing_token_path(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            env_file = Path(directory) / ".env"
            env_file.write_text("IGNORED=value\n")

            with self.assertRaisesRegex(SecretStoreError, "ровно один"):
                _token_file_from_local_env(env_file)

    def test_reads_separate_trade_token_path(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            env_file = Path(directory) / ".env"
            env_file.write_text(
                "INVEST_AGENT_TRADE_TOKEN_FILE=.local/secrets/bcs-trade-refresh-token\n"
            )

            path = _configured_path_from_local_env(
                env_file,
                "INVEST_AGENT_TRADE_TOKEN_FILE",
                "торговому токену",
            )

        self.assertEqual(
            path,
            PROJECT_ROOT / ".local" / "secrets" / "bcs-trade-refresh-token",
        )
