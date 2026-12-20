from __future__ import annotations

import tempfile
import unittest
from datetime import timedelta
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch

import test_risk_context as context_tests
from test_manager import NOW

from invest_agent.cli import main
from invest_agent.local_state import load_state, save_state
from invest_agent.risk_watch import acknowledge_watch, protective_inputs, run_watch


class ProtectiveEvidenceTests(unittest.TestCase):
    def test_expired_analysis_does_not_skip_protection_or_owner_exit(self):
        snapshot = SimpleNamespace(as_of=NOW)
        bonds = SimpleNamespace(positions=())
        evidence = {"facts": [], "owner_exits": [{"isin": "SOLD"}]}
        gaps = ["План позиции недействителен или истёк; требуется новый разбор"]
        with (
            patch("invest_agent.risk_watch.load_review_evidence", return_value=(evidence, gaps)),
            patch("invest_agent.risk_watch.ProtectionPolicy.from_toml"),
            patch(
                "invest_agent.risk_watch.run_protection", return_value={"alerts": ["checked"]}
            ) as run,
        ):
            result = protective_inputs(
                snapshot, Mock(), object(), bonds, object(), Path("policy"), Path("root")
            )
        self.assertEqual(result["alerts"], ["checked"])
        self.assertEqual(result["limitations"], gaps)
        self.assertEqual(run.call_args.args[-1], {"SOLD"})

    def test_unreadable_owner_exit_evidence_still_blocks_protection(self):
        with (
            patch(
                "invest_agent.risk_watch.load_review_evidence",
                return_value=({"facts": [], "owner_exits": [], "load_failed": True}, ["corrupt"]),
            ),
            patch("invest_agent.risk_watch.run_protection") as run,
        ):
            result = protective_inputs(
                SimpleNamespace(as_of=NOW),
                Mock(),
                object(),
                SimpleNamespace(positions=()),
                object(),
                Path("policy"),
                Path("root"),
            )
        self.assertEqual(result["status"], "EVIDENCE_FAILURE")
        run.assert_not_called()


class WatchDeliveryTests(unittest.TestCase):
    def test_interrupted_delivery_replays_until_acknowledged_then_quiet(self):
        _, _, bonds, _, dynamics, _, _, _, _ = context_tests.ContextTests().case()
        snapshot = SimpleNamespace(as_of=NOW, positions=tuple(r.position for r in bonds.positions))
        session = SimpleNamespace(snapshot=snapshot, access_token=object())
        alert = {"isin": "RISK", "level": 3, "action": "CRITICAL_REVIEW"}
        payload = {"alerts": [alert], "new_alerts": [alert]}
        with (
            tempfile.TemporaryDirectory() as folder,
            patch("invest_agent.risk_watch.BondPortfolioEnricher") as enricher,
            patch("invest_agent.risk_watch.PortfolioAssetDynamicsAnalyzer") as analyzer,
            patch("invest_agent.risk_watch.protective_inputs", return_value=payload),
            patch("invest_agent.risk_watch.poll_channels", return_value={"new_signals": []}),
        ):
            enricher.return_value.enrich.return_value = bonds
            analyzer.return_value.analyze.return_value = dynamics
            root = Path(folder)
            first = run_watch(session, object(), object(), root, moex=object())
            payload["new_alerts"] = []
            again = run_watch(session, object(), object(), root, moex=object())
            self.assertTrue(again["needs_attention"])
            self.assertEqual(len(again["pending_notices"]), 1)
            acknowledge_watch(root, first["checked_at"])
            quiet = run_watch(session, object(), object(), root, moex=object())
            self.assertFalse(quiet["needs_attention"])

    def test_acknowledgement_does_not_discard_later_alerts(self):
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            path = root / "state" / "risk-watch-latest.json"
            save_state(
                path,
                {
                    "schema_version": 1,
                    "pending_notices": [
                        {"checked_at": NOW.isoformat()},
                        {"checked_at": (NOW + timedelta(minutes=1)).isoformat()},
                    ],
                },
            )
            result = acknowledge_watch(root, NOW.isoformat())
            self.assertEqual(result["pending_batches"], 1)
            self.assertTrue(load_state(path)["needs_attention"])

    def test_ack_cli_never_loads_broker_token(self):
        with (
            tempfile.TemporaryDirectory() as folder,
            patch("invest_agent.cli.PROJECT_ROOT", Path(folder)),
            patch("invest_agent.cli._token_file_from_local_env") as token,
            patch("invest_agent.cli._package_executor") as executor,
            patch("builtins.print"),
        ):
            self.assertEqual(main(["risk-watch-ack", "--checked-at", NOW.isoformat()]), 0)
            token.assert_not_called()
            executor.assert_not_called()

    def test_watch_cli_uses_read_session_without_trade_executor(self):
        with (
            patch("invest_agent.cli._token_file_from_local_env"),
            patch("invest_agent.cli.PrivateFileRefreshTokenStore"),
            patch("invest_agent.cli.PortfolioReader") as reader,
            patch("invest_agent.risk_watch.run_watch", return_value={"status": "OK"}) as watch,
            patch("invest_agent.cli._package_executor") as executor,
            patch("invest_agent.cli.BcsTradeClient") as trade,
            patch("builtins.print"),
        ):
            self.assertEqual(main(["risk-watch", "--format", "json"]), 0)
            reader.return_value.refresh_session.assert_called_once()
            watch.assert_called_once()
            executor.assert_not_called()
            trade.assert_not_called()
