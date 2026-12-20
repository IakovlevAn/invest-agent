"""Use the same file, proposal and confirmation flow as Codex, with no broker."""

import hashlib
import io
import json
import tempfile
import unittest
from contextlib import redirect_stderr, redirect_stdout
from dataclasses import replace
from datetime import datetime, timedelta
from decimal import Decimal
from pathlib import Path
from unittest.mock import patch

from test_trade_proposal import (
    NOW,
    POLICY_PATH,
    MultiFakeBcsClient,
    basket_report_and_snapshot,
    new_candidate,
)

from invest_agent.approval import ApprovalViolation
from invest_agent.cli import main
from invest_agent.domain import Side
from invest_agent.trade_proposal import (
    CodexConfirmationGate,
    ExactTradeProposalBuilder,
    LocalTradeGateStore,
    TradeProposalPolicy,
    proposal_as_dict,
    validate_semantic_confirmation,
)


class TradeConfirmationTests(unittest.TestCase):
    def setUp(self):
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.store = LocalTradeGateStore(root)
        self.gate = CodexConfirmationGate(
            store=self.store, approval_ttl_seconds=600, now=lambda: NOW + timedelta(seconds=2)
        )
        policy, report, snapshot = basket_report_and_snapshot()
        builder = ExactTradeProposalBuilder(
            client=MultiFakeBcsClient(),
            investment_policy=policy,
            proposal_policy=TradeProposalPolicy.from_toml(POLICY_PATH),
            now=lambda: NOW,
        )
        report = replace(
            report,
            decisions=tuple(
                replace(d, recommended_reduce_rub=Decimal("2000")) for d in report.decisions
            ),
            new_bond_candidates=tuple(
                replace(
                    new_candidate(emitter_id=i, amount="7100"),
                    isin=f"RU000A00000{i}",
                    ticker=f"RU000A00000{i}",
                )
                for i in (4, 5)
            ),
        )
        self.packages = {}
        for side, items in ((Side.BUY, report.new_bond_candidates), (Side.SELL, report.decisions)):
            self.packages[side] = builder.build_manager_actions(
                report=report,
                snapshot=snapshot,
                access_token=object(),
                actions=tuple((item.isin, side) for item in items),
            )

    def test_explicit_intent_survives_case_spacing_and_assent(self):
        cases = {
            Side.BUY: [
                "да, согласовываю, покупай ",
                "Давай, согласовываю, закупай!",
                "согласовываю\nпокупай",
                "Купи",
                "согласовываю покупку",
                "Покупаем, подтверждаю",
                "Да, давай закупать",
                "Закупи предложенные бумаги",
            ],
            Side.SELL: [
                "да, согласовываю, продай",
                "Согласовываю, продай!",
                "согласовываю продажу",
                "продавай",
                "Продаём. Согласовываю.",
                "давай продавать",
                "Да, подтверждаю продажу предложенных позиций",
            ],
        }
        for side, examples in cases.items():
            other = self.packages[Side.SELL if side is Side.BUY else Side.BUY]
            for index, text in enumerate(examples):
                with self.subTest(side=side, text=text):
                    proposal = replace(self.packages[side], proposal_id=f"{side.value}-{index}")
                    self.store.save_proposal(other)
                    with self.assertRaisesRegex(ApprovalViolation, "side"):
                        self.gate.confirm_semantic(proposal_digest=other.digest, user_message=text)
                    self.assertFalse(self.store.approval_exists(other.digest))
                    self.store.save_proposal(proposal)
                    receipt = self.gate.confirm_semantic(
                        proposal_digest=proposal.digest, user_message=text
                    )
                    self.assertEqual(receipt.approval.proposal_digest, proposal.digest)
                    self.assertEqual(
                        receipt.confirmation_evidence_digest,
                        hashlib.sha256(text.encode()).hexdigest(),
                    )
                    self.assertFalse(receipt.orders_created)
                    with self.assertRaises(ApprovalViolation):
                        self.gate.confirm_semantic(
                            proposal_digest=proposal.digest, user_message=text
                        )

    def test_directional_reply_cannot_authorize_mixed_list(self):
        mixed = replace(
            self.packages[Side.BUY],
            orders=tuple(self.packages[side].orders[0] for side in (Side.BUY, Side.SELL)),
        )
        self.store.save_proposal(mixed)
        for text in ("да, согласовываю, покупай", "согласовываю, продай"):
            with self.subTest(text=text), self.assertRaisesRegex(ApprovalViolation, "side"):
                self.gate.confirm_semantic(proposal_digest=mixed.digest, user_message=text)
        self.assertFalse(self.store.approval_exists(mixed.digest))

    def test_no_inference_from_fragment_or_qualified_reply(self):
        for message in (
            "давай",
            "ок",
            "согласовываю",
            "давай согласовываю",
            "согласовываю отчёт",
            "согласовываю закупай?",
            "не согласовываю, закупай",
            "закупай\nСтоп!",
            "да, согласовываю, покупай, если цена упадёт",
            "согласовываю продажу позже",
            "Закупай и продай",
            "Продай\nЗакупай",
            "«да, согласовываю, покупай»",
            "закупай только первую",
            "продай 5",
            "покупаем по другой цене",
            "обсуждаем покупку",
            "исправь процесс продажи",
            "упрости подтверждение",
            "вчера я писал что согласовываю",
            "подбери и закупи подходящие бумаги",
            "Согласовываю\nУпрости интерфейс\nЗакупай\nОтмена",
        ):
            with self.subTest(message=message), self.assertRaises(ApprovalViolation):
                validate_semantic_confirmation(message)

    def test_approval_is_rejected_if_expired_revoked_or_superseded(self):
        buy, sell = self.packages[Side.BUY], self.packages[Side.SELL]
        self.store.save_proposal(buy)
        expired = CodexConfirmationGate(
            store=self.store, approval_ttl_seconds=600, now=lambda: buy.expires_at
        )
        with self.assertRaisesRegex(ApprovalViolation, "expired"):
            expired.confirm_semantic(proposal_digest=buy.digest, user_message="закупай")
        self.store.save_proposal(sell)
        with self.assertRaisesRegex(ApprovalViolation, "active proposal"):
            self.gate.confirm_semantic(proposal_digest=buy.digest, user_message="закупай")
        self.store.revoke_proposal(sell.digest, reason="test")
        with self.assertRaisesRegex(ApprovalViolation, "revoked"):
            self.gate.confirm_semantic(proposal_digest=sell.digest, user_message="продавай")
        self.assertFalse(any(self.store.approved.glob("*.json")))

    def test_single_file_reply_through_cli_records_one_receipt_without_submission(self):
        buy = self.packages[Side.BUY]
        self.assertEqual([x.quantity_units for x in buy.orders], [7, 7])
        self.store.save_proposal(buy)
        reply = self.store.root / "reply.txt"
        reply.write_text("да, согласовываю, покупай ", encoding="utf-8")
        args = [
            "confirm",
            "--digest",
            buy.digest,
            "--confirmation-file",
            str(reply),
            "--format",
            "json",
        ]
        out = io.StringIO()
        with (
            patch("invest_agent.cli.TRADE_GATE_ROOT", self.store.root),
            patch("invest_agent.trade_proposal.datetime", wraps=datetime) as clock,
            patch("invest_agent.cli._package_executor", side_effect=AssertionError),
            patch("invest_agent.cli._configured_path_from_local_env", side_effect=AssertionError),
            redirect_stdout(out),
            redirect_stderr(io.StringIO()),
        ):
            clock.now.return_value = NOW + timedelta(seconds=1)
            self.assertEqual(main(args), 0)
            saved = json.loads(out.getvalue())
        self.assertFalse(saved["orders_created"])
        self.assertEqual(saved["proposal_digest"], buy.digest)
        self.assertEqual(len(list(self.store.approved.glob("*.json"))), 1)
        self.assertEqual(self.store.active_unapproved_digests(now=NOW), ())
        self.assertEqual(proposal_as_dict(buy)["confirmation_examples"][0], "Закупай")

    def _question(self, proposal):
        from invest_agent.trade_dialog import register_question

        self.store.save_proposal(proposal)
        return register_question(self.store, proposal, turn_id="ask", now=NOW)

    @staticmethod
    def _dialog(question, reply="ок"):
        start = int(NOW.timestamp())
        return {
            "thread": {"id": "test-dialog"},
            "turns": [
                {
                    "id": "reply",
                    "status": "inProgress",
                    "startedAt": start + 2,
                    "items": [
                        {
                            "type": "userMessage",
                            "id": "owner",
                            "content": [{"type": "text", "text": reply}],
                        }
                    ],
                },
                {
                    "id": "ask",
                    "status": "completed",
                    "startedAt": start - 5,
                    "completedAt": start + 1,
                    "items": [
                        {
                            "type": "agentMessage",
                            "phase": "final_answer",
                            "id": "question",
                            "text": question,
                        }
                    ],
                },
            ],
        }

    def test_short_reply_is_scoped_to_one_question_and_one_side(self):
        for side in (Side.BUY, Side.SELL):
            for answer in ("ок", "OK!", "Да", "Окей", "да, давай", "Согласовываю", "хорошо"):
                with (
                    self.subTest(side=side, answer=answer),
                    patch.dict("os.environ", CODEX_THREAD_ID="test-dialog"),
                ):
                    p = replace(self.packages[side], proposal_id=side.value + answer)
                    question = self._question(p)
                    for order in p.orders:
                        self.assertIn(order.ticker, question)
                        self.assertIn(f"{order.quantity_units} шт.", question)
                        self.assertIn(str(order.limit_price).replace(".", ",") + "%", question)
                    ctx = self._dialog(question, answer)
                    receipt = self.gate.confirm_semantic(
                        proposal_digest=p.digest, reply_context=ctx
                    )
                    self.assertEqual(self.store.load_approval(p.digest), receipt)
                    self.assertEqual(receipt.confirmation_mode, "CODEX_REPLY")
                    self.assertFalse(receipt.orders_created)
                    with self.assertRaises(ApprovalViolation):
                        self.gate.confirm_semantic(proposal_digest=p.digest, reply_context=ctx)

    def test_unrelated_or_ambiguous_context_cannot_approve(self):
        self.enterContext(patch.dict("os.environ", CODEX_THREAD_ID="test-dialog"))
        p = self.packages[Side.BUY]
        question = self._question(p)
        variants = [
            self._dialog(question, text)
            for text in (
                "Ок?",
                "ок, но только одну",
                "ок\nСтоп",
                "ОК если будет дешевле",
                "ок, продай",
                "ок к отчёту",
                "«ок»",
                "не надо",
                "готово",
                "",
            )
        ]
        for other in (
            "Обновить отчёт?",
            "Покупаем?",
            "Обновить отчёт?\n" + question,
            question.replace("7 шт.", "8 шт."),
            question + "\nА отчёт обновлю позже",
        ):
            variants.append(self._dialog(other))
        for which, key, value in (
            (1, "id", "another-question"),
            (0, "status", "completed"),
            (1, "completedAt", int(NOW.timestamp()) - 1),
            (0, "nextItemCursor", "truncated"),
            (1, "status", "interrupted"),
            (0, "startedAt", int(NOW.timestamp()) + 20),
        ):
            ctx = self._dialog(question)
            ctx["turns"][which][key] = value
            variants.append(ctx)
        for which, key, value in ((0, "type", "agentMessage"), (1, "phase", "commentary")):
            ctx = self._dialog(question)
            ctx["turns"][which]["items"][0][key] = value
            variants.append(ctx)
        ctx = self._dialog(question)
        ctx["thread"]["id"] = "other"
        variants.append(ctx)
        ctx = self._dialog(question)
        ctx["turns"][0]["items"].append({"type": "userMessage", "content": []})
        variants.append(ctx)
        ctx = self._dialog(question)
        ctx["turns"][0]["items"][0]["content"].append({"type": "image"})
        variants.append(ctx)
        ctx = self._dialog(question)
        ctx["turns"].insert(1, {"id": "intervening-turn"})
        variants.append(ctx)
        for ctx in variants:
            with self.subTest(ctx=ctx), self.assertRaises(ApprovalViolation):
                self.gate.confirm_semantic(proposal_digest=p.digest, reply_context=ctx)
        with self.assertRaises(ApprovalViolation):
            self.gate.confirm_semantic(proposal_digest=p.digest, user_message="ок")
        self.assertFalse(self.store.approval_exists(p.digest))

    def test_reply_cannot_follow_a_refresh_or_a_revocation(self):
        from invest_agent.trade_dialog import register_question

        self.enterContext(patch.dict("os.environ", CODEX_THREAD_ID="test-dialog"))
        p = self.packages[Side.BUY]
        question = self._question(p)
        ctx = self._dialog(question)
        with self.assertRaises(ApprovalViolation):
            register_question(self.store, p, turn_id="different-turn", now=NOW)
        with self.assertRaises(ApprovalViolation):
            CodexConfirmationGate(
                store=self.store, approval_ttl_seconds=600, now=lambda: p.expires_at
            ).confirm_semantic(proposal_digest=p.digest, reply_context=ctx)
        other = replace(p, proposal_id="new")
        self.store.save_proposal(other)
        for target in (p, other):
            with self.assertRaises(ApprovalViolation):
                self.gate.confirm_semantic(proposal_digest=target.digest, reply_context=ctx)
        register_question(self.store, other, turn_id="new-turn", now=NOW)
        with self.assertRaises(ApprovalViolation):
            self.gate.confirm_semantic(proposal_digest=other.digest, reply_context=ctx)
        self.store.revoke_proposal(other.digest, reason="cancel")
        with self.assertRaises(ApprovalViolation):
            self.gate.confirm_semantic(proposal_digest=other.digest, reply_context=ctx)
        self.assertFalse(any(self.store.approved.glob("*.json")))

    def test_short_reply_cli_has_no_broker_access(self):
        p = self.packages[Side.SELL]
        self.store.save_proposal(p)
        with (
            patch.dict("os.environ", CODEX_THREAD_ID="test-dialog"),
            patch("invest_agent.cli.TRADE_GATE_ROOT", self.store.root),
            patch("invest_agent.cli.datetime", wraps=datetime) as cli_clock,
            patch("invest_agent.trade_proposal.datetime", wraps=datetime) as gate_clock,
            patch("invest_agent.cli._package_executor", side_effect=AssertionError),
            patch("invest_agent.cli._token_file_from_local_env", side_effect=AssertionError),
            patch("invest_agent.cli._configured_path_from_local_env", side_effect=AssertionError),
            redirect_stdout(io.StringIO()) as out,
        ):
            cli_clock.now.return_value = NOW
            gate_clock.now.return_value = NOW + timedelta(seconds=2)
            self.assertEqual(main(["trade-question", "--digest", p.digest, "--turn-id", "ask"]), 0)
            question = out.getvalue().strip()
            self.assertNotIn(p.digest, question)
            self.assertIn("Продаём", question)
            self.assertFalse(self.store.approval_exists(p.digest))
            out.seek(0)
            out.truncate(0)
            with patch("sys.stdin", io.StringIO(json.dumps(self._dialog(question)))):
                self.assertEqual(
                    main(["confirm", "--digest", p.digest, "--reply-context", "--format", "json"]),
                    0,
                )
            receipt = json.loads(out.getvalue())
            self.assertEqual(receipt["proposal_digest"], p.digest)
            self.assertFalse(receipt["orders_created"])

    def test_mixed_list_never_asks_for_a_short_reply(self):
        self.enterContext(patch.dict("os.environ", CODEX_THREAD_ID="test-dialog"))
        mixed = replace(
            self.packages[Side.BUY],
            orders=tuple(self.packages[s].orders[0] for s in (Side.BUY, Side.SELL)),
        )
        with self.assertRaises(ApprovalViolation):
            self._question(mixed)
