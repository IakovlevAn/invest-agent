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
    def test_acknowledgement_after_direction_still_requires_a_single_complete_clause(self):
        for text in ("Да давай закупай всё ок", "Покупай, я ок!", "Продавай. Окей"):
            with self.subTest(text=text):
                self.assertIn("ай", validate_semantic_confirmation(text))
        for text in (
            "я ок",
            "всё ок",
            "да давай всё ок",
            "если падает покупай, всё ок",
            "продавай, всё ок?",
            "не покупай, я ок",
            "покупай, всё ок\nСтоп",
            "покупай, я ок, но лимит выше",
            "продай и покупай, всё ок",
            "поправь код, давай покупай, всё ок",
            "покупай, все ок\nтолько на часть",
        ):
            with self.subTest(text=text), self.assertRaises(ApprovalViolation):
                validate_semantic_confirmation(text)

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

    def test_explicit_repair_and_trade_is_scoped_and_preserves_every_character(self):
        self.enterContext(patch.dict("os.environ", CODEX_THREAD_ID="test-dialog"))
        for side, text in (
            (Side.SELL, "Исправь код и продай, пожалуйста!"),
            (Side.BUY, "давай почини интерфейс и закупай"),
            (Side.SELL, "ПОЧИНИ КОД И ПРОДАЙ, ПОЖАЛУЙСТА\n"),
            (Side.BUY, "Купи и исправь ошибку. Ты уже достала!"),
        ):
            with self.subTest(side=side, text=text):
                p = replace(self.packages[side], proposal_id=str(hash(text)))
                self.store.save_proposal(p)
                with self.assertRaises(ApprovalViolation):
                    self.gate.confirm_semantic(proposal_digest=p.digest, user_message=text)
                question = self._question(p)
                ctx = self._interpreted(p, self._dialog(question, text), intent="authorize")
                with (
                    patch.dict("os.environ", CODEX_THREAD_ID="other-chat"),
                    self.assertRaises(ApprovalViolation),
                ):
                    self.gate.confirm_semantic(proposal_digest=p.digest, reply_context=ctx)
                altered = self._dialog(question, text + " ")
                altered["interpretation"] = ctx["interpretation"]
                with self.assertRaises(ApprovalViolation):
                    self.gate.confirm_semantic(proposal_digest=p.digest, reply_context=altered)
                receipt = self.gate.confirm_semantic(proposal_digest=p.digest, reply_context=ctx)
                self.assertEqual(receipt.confirmation_mode, "CODEX_REPLY")
                self.assertEqual(receipt.approval.proposal_digest, p.digest)
                self.assertFalse(receipt.orders_created)
                with self.assertRaises(ApprovalViolation):
                    self.gate.confirm_semantic(proposal_digest=p.digest, user_message=text)

    def test_compound_command_cannot_change_or_revive_terms(self):
        self.enterContext(patch.dict("os.environ", CODEX_THREAD_ID="test-dialog"))
        p = self.packages[Side.SELL]
        self._question(p)
        for text in (
            "исправь и покупай",
            "правь и продавай?",
            "исправь и не продавай",
            "правь цену и продавай",
            "продай и поправь количество",
            "правь и продавай по рынку",
            "исправь и продай если выросло",
            "правь и продавай\nСтоп",
            "поправь код и продавай только часть",
            "правь и продавай, а потом покупай",
            "правь и давай",
            "исправь",
            "поправь код и продай но уточни условия",
            "«правь и продавай»",
            "исправь код и продавай 10",
            "почини и перевыставляй",
        ):
            with self.subTest(text=text), self.assertRaises(ApprovalViolation):
                self.gate.confirm_semantic(proposal_digest=p.digest, user_message=text)
        with self.assertRaises(ApprovalViolation):
            CodexConfirmationGate(
                store=self.store, approval_ttl_seconds=600, now=lambda: p.expires_at
            ).confirm_semantic(proposal_digest=p.digest, user_message="исправь и продай")
        self.store.revoke_proposal(p.digest, reason="test")
        with self.assertRaises(ApprovalViolation):
            self.gate.confirm_semantic(proposal_digest=p.digest, user_message="исправь и продай")
        self.assertFalse(self.store.approval_exists(p.digest))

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

    def _interpreted(self, p, ctx, *, intent, store=None, review=None, **changes):
        """Fixture for the conversational agent's assessment, never a classifier."""
        from invest_agent.trade_dialog import review_reply

        if review is None:
            review = review_reply(store or self.store, p, ctx, NOW + timedelta(seconds=2))
        decision = {key: review[key] for key in ("reference", "message_id", "proposal_digest")}
        decision.update(
            intent=intent,
            side=p.orders[0].side.value,
            scope="all_displayed_orders",
            changes=[],
            conditions=[],
            objections=[],
            ambiguities=[],
        )
        decision.update(changes)
        return {**ctx, "interpretation": decision}

    def test_model_assessment_is_required_even_for_an_explicit_command(self):
        from invest_agent.trade_dialog import review_reply

        self.enterContext(patch.dict("os.environ", CODEX_THREAD_ID="test-dialog"))
        p = self.packages[Side.BUY]
        question = self._question(p)
        ctx = self._dialog(question, "покупай")
        with self.assertRaises(ApprovalViolation):
            self.gate.confirm_semantic(proposal_digest=p.digest, user_message="покупай")
        for value in (None, {}, True, "authorize", {"intent": "authorize"}):
            malformed = {**ctx, "interpretation": value}
            with self.assertRaises(ApprovalViolation):
                review_reply(self.store, p, malformed, NOW + timedelta(seconds=2))
            with self.assertRaises(ApprovalViolation):
                self.gate.confirm_semantic(proposal_digest=p.digest, reply_context=malformed)
        self.assertFalse(self.store.approval_exists(p.digest))

    def test_interpretation_cannot_move_to_different_evidence_or_modify_terms(self):
        from copy import deepcopy

        self.enterContext(patch.dict("os.environ", CODEX_THREAD_ID="test-dialog"))
        p = self.packages[Side.BUY]
        question = self._question(p)
        ctx = self._interpreted(p, self._dialog(question), intent="authorize")
        for key, value in (
            ("side", "SELL"),
            ("scope", "some_orders"),
            ("intent", True),
            ("intent", "reject"),
            ("intent", "unrelated"),
            ("conditions", ["later"]),
            ("changes", ["quantity"]),
            ("objections", ["veto"]),
            ("ambiguities", ["side"]),
            ("reference", "other"),
            ("message_id", "other"),
            ("proposal_digest", "other"),
            ("changes", False),
            ("unknown", "ignored"),
        ):
            changed = deepcopy(ctx)
            changed["interpretation"][key] = value
            with self.subTest(key=key), self.assertRaises(ApprovalViolation):
                self.gate.confirm_semantic(proposal_digest=p.digest, reply_context=changed)
        for key in ctx["interpretation"]:
            incomplete = deepcopy(ctx)
            del incomplete["interpretation"][key]
            with self.subTest(missing=key), self.assertRaises(ApprovalViolation):
                self.gate.confirm_semantic(proposal_digest=p.digest, reply_context=incomplete)
        for turn, key, value in (
            (0, "id", "replacement"),
            (1, "id", "another"),
            (0, "content", [{"type": "text", "text": "ок\nСтоп"}]),
            (1, "text", "Другое сообщение\n" + question),
        ):
            changed = deepcopy(ctx)
            changed["turns"][turn]["items"][0][key] = value
            with self.subTest(turn=turn, key=key), self.assertRaises(ApprovalViolation):
                self.gate.confirm_semantic(proposal_digest=p.digest, reply_context=changed)
        self.assertFalse(self.store.approval_exists(p.digest))

    def test_same_reply_after_discussion_of_rules_and_after_a_trade_question(self):
        from invest_agent.trade_dialog import review_reply

        self.enterContext(patch.dict("os.environ", CODEX_THREAD_ID="test-dialog"))
        p = self.packages[Side.BUY]
        question = self._question(p)
        response = "именно так и сделаем"
        discussion = self._dialog("Упростить подтверждение в проекте?", response)
        with self.assertRaises(ApprovalViolation):
            review_reply(self.store, p, discussion, NOW + timedelta(seconds=2))
        self.assertFalse(self.store.approval_exists(p.digest))
        ctx = self._interpreted(p, self._dialog(question, response), intent="authorize")
        receipt = self.gate.confirm_semantic(proposal_digest=p.digest, reply_context=ctx)
        self.assertEqual(receipt.approval.proposal_digest, p.digest)
        self.assertFalse(receipt.orders_created)

    def test_chat_accepts_free_form_with_only_the_scoped_model_decision(self):
        self.enterContext(patch.dict("os.environ", CODEX_THREAD_ID="test-dialog"))
        self.enterContext(
            patch(
                "invest_agent.trade_proposal.validate_semantic_confirmation",
                side_effect=AssertionError,
            )
        )
        for reply, intent in (
            ("Расскажи, как прошло. Отправлять будем потом.", "defer"),
            ("Оформляй как показала, только не продавай вторую бумагу.", "revise"),
            ("Ты предлагаешь именно это?", "clarify"),
            ("Да, это про доработку правил.", "unrelated"),
            ("Сделка отменяется.", "reject"),
            ("В таком виде можно отправлять. Потом расскажи, как прошло.", "authorize"),
            ("Оформляй как показала, только не переспрашивай.", "authorize"),
            ("Go ahead as proposed.", "authorize"),
        ):
            with self.subTest(reply=reply):
                p = replace(self.packages[Side.SELL], proposal_id=str(hash(intent + reply)))
                question = self._question(p)
                ctx = self._interpreted(p, self._dialog(question, reply), intent=intent)
                if intent == "authorize":
                    receipt = self.gate.confirm_semantic(
                        proposal_digest=p.digest, reply_context=ctx
                    )
                    self.assertFalse(receipt.orders_created)
                    self.assertNotIn(reply, json.dumps(receipt.as_dict(), ensure_ascii=False))
                else:
                    with self.assertRaises(ApprovalViolation):
                        self.gate.confirm_semantic(proposal_digest=p.digest, reply_context=ctx)
                    self.assertFalse(self.store.approval_exists(p.digest))
                    self.store.revoke_proposal(p.digest, reason="end fixture")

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
                    ctx = self._interpreted(p, self._dialog(question, answer), intent="authorize")
                    receipt = self.gate.confirm_semantic(
                        proposal_digest=p.digest, reply_context=ctx
                    )
                    self.assertEqual(self.store.load_approval(p.digest), receipt)
                    self.assertEqual(receipt.confirmation_mode, "CODEX_REPLY")
                    self.assertFalse(receipt.orders_created)
                    with self.assertRaises(ApprovalViolation):
                        self.gate.confirm_semantic(proposal_digest=p.digest, reply_context=ctx)

    def test_past_failure_is_separate_from_a_bound_purchase_instruction(self):
        self.enterContext(patch.dict("os.environ", CODEX_THREAD_ID="test-dialog"))
        for reply in (
            "Почему не сработало\n\nдавай покупай \n\nдоработай чтобы такого не было \n",
            "Почему не сработало?\nПокупай!",
            "ОК давай",
            "Мне ок",
            "Я ок",
            "Всё ок",
            "да делай конечно",
            ")))\n\nпокупай",
            "да, делай)))",
        ):
            with self.subTest(reply=reply):
                p = replace(self.packages[Side.BUY], proposal_id=reply)
                question = self._question(p)
                ctx = self._interpreted(p, self._dialog(question, reply), intent="authorize")
                receipt = self.gate.confirm_semantic(proposal_digest=p.digest, reply_context=ctx)
                self.assertEqual(receipt.approval.proposal_digest, p.digest)
                self.assertFalse(receipt.orders_created)
                with self.assertRaises(ApprovalViolation):
                    self.gate.confirm_semantic(proposal_digest=p.digest, reply_context=ctx)

    def test_unassessed_message_or_existing_journal_cannot_authorize(self):
        self.enterContext(patch.dict("os.environ", CODEX_THREAD_ID="test-dialog"))
        p = self.packages[Side.BUY]
        question = self._question(p)
        for message in (
            "Почему не получилось?",
            "почему не получилось\nдоработай чтобы такого не было",
            "почему не получилось\nок",
            "почему не получилось\nдавай покупай?",
            "почему не получилось\nне покупай",
            "почему не получилось\nпокупай\nСтоп!",
            "почему не получилось\nпокупай если дешевле",
            "почему не получилось\nпродавай",
            "почему не получилось\nпокупай\nпокупай",
            "почему не получилось\nпокупай на все",
            "почему не получилось\n«давай покупай»",
            "почему не получилось купить?",
            "почему не получилось\nдавай покупай\nдоработай чтобы такого не было, но отмени",
            "Почему не получилось?\nПокупай\nпоменяй цену",
            "мне ок доработать код",
            "доверяю твоему выбору",
            "почему не получилось?\nок, не сейчас",
            ")))\nне покупай",
            "да делай если дешевле",
            ")))\nпродавай",
            "да делай конечно\nстоп",
            "да делай по рынку",
            "да действуй по своему выбору",
        ):
            with self.subTest(message=message), self.assertRaises(ApprovalViolation):
                self.gate.confirm_semantic(
                    proposal_digest=p.digest, reply_context=self._dialog(question, message)
                )
        assessed = self._interpreted(
            p, self._dialog(question, "почему не получилось?\nдавай покупай"), intent="authorize"
        )
        history = self.store.root / "executions"
        history.mkdir(exist_ok=True)
        (history / f"{p.digest}.json").write_text("{}")
        with self.assertRaises(ApprovalViolation):
            self.gate.confirm_semantic(
                proposal_digest=p.digest,
                reply_context=assessed,
            )
        self.assertFalse(self.store.approval_exists(p.digest))

    def test_prepare_can_bind_before_display_and_never_approve(self):
        from invest_agent.cli import _include_trade_question
        from invest_agent.trade_dialog import question_for

        p = self.packages[Side.BUY]
        self.store.save_proposal(p)
        data = {**proposal_as_dict(p), "review_markdown": "Проверенный список"}
        with (
            patch.dict("os.environ", CODEX_THREAD_ID="test-dialog"),
            patch("invest_agent.cli.TRADE_GATE_ROOT", self.store.root),
            patch("invest_agent.cli.datetime", wraps=datetime) as clock,
        ):
            clock.now.return_value = NOW
            for state in (
                "CANCELLED_BY_OWNER",
                "REQUEST_EXPIRED",
                "WAITING_FOR_SESSION",
                "RECONCILIATION_REQUIRED",
                "COMPLETE",
                "APPROVED_AWAITING_ISOLATED_EXECUTOR",
            ):
                inactive = {**data, "state": state}
                _include_trade_question(inactive, "ask")
                self.assertNotIn("trade_question", inactive)
            _include_trade_question(data, None)
            self.assertNotIn("trade_question", data)
            _include_trade_question(data, "ask")
            self.assertEqual(data["trade_question"], question_for(p))
            self.assertEqual(data["review_markdown"].splitlines()[-1], data["trade_question"])
            self.assertFalse(self.store.approval_exists(p.digest))
            self.gate.confirm_semantic(
                proposal_digest=p.digest,
                reply_context=self._interpreted(
                    p, self._dialog(data["review_markdown"], "ок давай"), intent="authorize"
                ),
            )

    def test_cli_prepared_list_to_bound_reply_without_broker_or_duplicate(self):
        from test_requested_purchase import saved_request

        with (
            tempfile.TemporaryDirectory() as temp,
            patch.dict("os.environ", CODEX_THREAD_ID="test-dialog"),
            patch("invest_agent.cli._package_executor", side_effect=AssertionError),
            patch("invest_agent.cli._token_file_from_local_env", side_effect=AssertionError),
            patch("invest_agent.cli._configured_path_from_local_env", side_effect=AssertionError),
            patch("invest_agent.cli.datetime", wraps=datetime) as cli_clock,
            patch("invest_agent.requested_purchase.datetime", wraps=datetime) as purchase_clock,
            patch("invest_agent.trade_proposal.datetime", wraps=datetime) as gate_clock,
            redirect_stdout(io.StringIO()) as out,
        ):
            path, store, package = saved_request(temp, now=NOW)
            self.enterContext(patch("invest_agent.cli.TRADE_GATE_ROOT", store.root))
            cli_clock.now.return_value = purchase_clock.now.return_value = NOW
            gate_clock.now.return_value = NOW + timedelta(seconds=2)
            cmd = [
                "proposal",
                "--orders-file",
                str(path),
                "--question-turn-id",
                "ask",
                "--format",
                "json",
            ]
            self.assertEqual(main(cmd), 0)
            pending = json.loads(out.getvalue())
            self.assertEqual(pending["proposal_digest"], package.digest)
            self.assertNotIn("confirmation_examples", pending)
            self.assertEqual(pending["confirmation_mode"], "CODEX_REPLY")
            self.assertFalse(store.approval_exists(package.digest))
            self.assertFalse(pending["orders_created"])
            ctx = self._dialog(
                pending["trade_question"], "Почему не получилось?\nДавай покупай\nИсправь код"
            )
            out.seek(0)
            out.truncate(0)
            cli_clock.now.return_value = NOW + timedelta(seconds=2)
            with patch("sys.stdin", io.StringIO(json.dumps(ctx))):
                self.assertEqual(main(["review-reply", "--digest", package.digest]), 0)
            review = json.loads(out.getvalue())
            self.assertNotIn("Давай покупай", json.dumps(review, ensure_ascii=False))
            self.assertFalse(store.approval_exists(package.digest))
            out.seek(0)
            out.truncate(0)
            ctx = self._interpreted(package, ctx, intent="authorize", review=review)
            with patch("sys.stdin", io.StringIO(json.dumps(ctx))):
                self.assertEqual(
                    main(
                        [
                            "confirm",
                            "--digest",
                            package.digest,
                            "--reply-context",
                            "--format",
                            "json",
                        ]
                    ),
                    0,
                )
            receipt = json.loads(out.getvalue())
            self.assertFalse(receipt["orders_created"])
            self.assertEqual(receipt["proposal_digest"], package.digest)
            purchase_clock.now.return_value = NOW + timedelta(seconds=3)
            out.seek(0)
            out.truncate(0)
            self.assertEqual(main(cmd), 0)
            self.assertNotIn("trade_question", json.loads(out.getvalue()))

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
        valid = self._interpreted(p, self._dialog(question), intent="authorize")
        for ctx in variants:
            ctx["interpretation"] = valid["interpretation"]
            with self.subTest(ctx=ctx), self.assertRaises(ApprovalViolation):
                self.gate.confirm_semantic(proposal_digest=p.digest, reply_context=ctx)

        with self.assertRaises(ApprovalViolation):
            self.gate.confirm_semantic(proposal_digest=p.digest, user_message="ок")
        self.assertFalse(self.store.approval_exists(p.digest))

    def test_multiple_assents_require_an_exact_registered_question(self):
        self.enterContext(patch.dict("os.environ", CODEX_THREAD_ID="test-dialog"))
        for side in (Side.BUY, Side.SELL):
            for index, message in enumerate(
                (
                    "да ок давай ",
                    "Да, ОК, давай!!!",
                    "да\nок\nдавай",
                    "Ок, да, хорошо, подтверждаю",
                    "Да выполняй, выполняй",
                    "да, конечно, давай)))",
                    "Да, я согласен, пожалуйста",
                    "ОК! Да! Давай!",
                )
            ):
                with self.subTest(message=message, side=side):
                    proposal = replace(self.packages[side], proposal_id=f"{side}-{index}")
                    question = self._question(proposal)
                    with self.assertRaises(ApprovalViolation):
                        self.gate.confirm_semantic(
                            proposal_digest=proposal.digest, user_message=message
                        )
                    with self.assertRaisesRegex(ApprovalViolation, "final line"):
                        self.gate.confirm_semantic(
                            proposal_digest=proposal.digest,
                            reply_context=self._dialog("Обзор портфеля", message),
                        )
                    receipt = self.gate.confirm_semantic(
                        proposal_digest=proposal.digest,
                        reply_context=self._interpreted(
                            proposal, self._dialog(question, message), intent="authorize"
                        ),
                    )
                    self.assertEqual(receipt.approval.proposal_digest, proposal.digest)
                    self.assertFalse(receipt.orders_created)

    def test_uninterpreted_message_is_never_an_authorization(self):
        self.enterContext(patch.dict("os.environ", CODEX_THREAD_ID="test-dialog"))
        for side, same, other in ((Side.BUY, "покупай", "продай"), (Side.SELL, "продавай", "купи")):
            p = self.packages[side]
            question = self._question(p)
            for message in (
                "да ок давай?",
                "да ок давай\nнет",
                "да но давай",
                "не да ок давай",
                "да ок, только половину",
                "да ок если цена упадет",
                "ок давай на все",
                "да ок пусть 4",
                "да ок давай по рынку",
                "да, ок или давай",
                "да ок давай потом",
                "да ок давай и снизь концентрацию",
                "да ок давай исправь правила",
                "да ок давай\nотмена",
                "пожалуйста",
                "да ок давай\nне покупай",
                "да ок давай\nне продавай",
                f"да ок {other}",
                f"{same} и {other}",
                f"да, {same} {same}",
                f"да ок {same}, {other}",
                f"да ок {same} из отчёта",
            ):
                with self.subTest(message=message), self.assertRaises(ApprovalViolation):
                    self.gate.confirm_semantic(
                        proposal_digest=p.digest, reply_context=self._dialog(question, message)
                    )
            self.assertFalse(self.store.approval_exists(p.digest))
            self.gate.confirm_semantic(
                proposal_digest=p.digest,
                reply_context=self._interpreted(
                    p, self._dialog(question, f"да ок давай {same}, пожалуйста"), intent="authorize"
                ),
            )

    def test_one_reply_one_fake_broker_order_even_on_retry(self):
        import test_executor as fake

        from invest_agent.trade_dialog import register_question

        with (
            tempfile.TemporaryDirectory() as temp,
            patch.dict("os.environ", CODEX_THREAD_ID="test-dialog"),
        ):
            p = fake.proposal()
            clock = fake.MutableClock()
            executor, broker, _ = fake.ExactPackageExecutorTests()._executor(
                temp, p, approve=False, clock=clock
            )
            store = LocalTradeGateStore(Path(temp) / "gate")
            self.assertEqual({order.side for order in p.orders}, {Side.BUY})
            question = register_question(store, p, turn_id="ask", now=clock.now())
            clock.sleep(2)
            gate = CodexConfirmationGate(store=store, approval_ttl_seconds=600, now=clock.now)
            ctx = self._interpreted(
                p,
                self._dialog(question, "покупай, пожалуйста, хватит переспрашивать"),
                intent="authorize",
                store=store,
            )
            receipt = gate.confirm_semantic(proposal_digest=p.digest, reply_context=ctx)
            self.assertEqual(broker.create_count, 0)
            with self.assertRaises(ApprovalViolation):
                gate.confirm_semantic(proposal_digest=p.digest, reply_context=ctx)
            for _ in range(2):
                result = executor.execute(receipt.approval.proposal_digest)
                self.assertEqual(result.state, "COMPLETE")
            self.assertEqual(broker.create_count, 1)
            self.assertEqual(tuple(broker.created.values()), p.orders)

    def test_reply_cannot_follow_a_refresh_or_a_revocation(self):
        from invest_agent.trade_dialog import register_question

        self.enterContext(patch.dict("os.environ", CODEX_THREAD_ID="test-dialog"))
        p = self.packages[Side.BUY]
        question = self._question(p)
        ctx = self._interpreted(p, self._dialog(question), intent="authorize")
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

    def test_explicit_redisplay_binds_only_the_new_question_without_changing_terms(self):
        from invest_agent.trade_dialog import register_question

        self.enterContext(patch.dict("os.environ", CODEX_THREAD_ID="test-dialog"))
        p = self.packages[Side.SELL]
        question = self._question(p)
        path = self.store.root / "questions" / f"{p.digest}.json"
        original = path.read_bytes()
        later = NOW + timedelta(seconds=1)
        with (
            patch.dict("os.environ", CODEX_THREAD_ID="wrong-chat"),
            self.assertRaises(ApprovalViolation),
        ):
            register_question(self.store, p, turn_id="next", now=later, redisplay=True)
        for _ in range(2):
            self.assertEqual(
                register_question(self.store, p, turn_id="next", now=later, redisplay=True),
                question,
            )
        self.assertEqual(path.read_bytes(), original)
        self.assertEqual(self.store.load_proposal(p.digest), p)
        with self.assertRaises(ApprovalViolation):
            register_question(
                self.store, p, turn_id="ask", now=later + timedelta(seconds=1), redisplay=True
            )
        with self.assertRaises(ApprovalViolation):
            self.gate.confirm_semantic(
                proposal_digest=p.digest, reply_context=self._dialog(question)
            )
        ctx = self._dialog(question)
        ctx["turns"][1]["id"] = "next"
        ctx["turns"][1]["completedAt"] = int(NOW.timestamp())
        with self.assertRaises(ApprovalViolation):
            self.gate.confirm_semantic(proposal_digest=p.digest, reply_context=ctx)
        ctx["turns"][1]["completedAt"] = int(later.timestamp())
        ctx = self._interpreted(p, ctx, intent="authorize")
        self.gate.confirm_semantic(proposal_digest=p.digest, reply_context=ctx)
        with self.assertRaises(ApprovalViolation):
            register_question(
                self.store, p, turn_id="third", now=later + timedelta(seconds=2), redisplay=True
            )

    def test_redisplay_does_not_create_or_renew_a_proposal(self):
        from invest_agent.trade_dialog import register_question

        self.enterContext(patch.dict("os.environ", CODEX_THREAD_ID="test-dialog"))
        p = self.packages[Side.SELL]
        self.store.save_proposal(p)
        with self.assertRaises(ApprovalViolation):
            register_question(self.store, p, turn_id="unregistered", now=NOW, redisplay=True)
        register_question(self.store, p, turn_id="ask", now=NOW)
        with self.assertRaises(ApprovalViolation):
            register_question(self.store, p, turn_id="later", now=p.expires_at, redisplay=True)
        self.store.revoke_proposal(p.digest, reason="withdrawn")
        with self.assertRaises(ApprovalViolation):
            register_question(
                self.store, p, turn_id="later", now=NOW + timedelta(seconds=1), redisplay=True
            )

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
            ctx = self._interpreted(p, self._dialog(question), intent="authorize")
            with patch("sys.stdin", io.StringIO(json.dumps(ctx))):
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
