"""Recognize an affirmative reply only to a registered, exact trade question.

The conversation adapter supplies adjacent turns from the live Codex thread.
This module has no broker or credential access. A pending proposal by itself
never gives a short acknowledgement a financial meaning.
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import unicodedata
from datetime import datetime

from .approval import ApprovalViolation
from .domain import OrderType, Side

_AFFIRMATIVE = re.compile(
    r"(?:да|ок|ok|окей|okay|ага|хорошо|давай|согласен|согласна|согласовываю|"
    r"подтверждаю|одобряю|согласовано|всё верно|все верно)"
    r"(?:[, ]+(?:да|ок|ok|давай|подтверждаю|согласен|согласна|согласовываю))?[.!]*"
)


def _require(ok):
    if not ok:
        raise ApprovalViolation("short reply does not match the live trade question")


def _thread():
    thread = os.environ.get("CODEX_THREAD_ID")
    _require(thread and thread.strip())
    return thread


def _hash(value):
    raw = json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()


def question_for(proposal):
    """Use only the authorized direction, security, quantity and limit in the question."""
    orders = proposal.orders
    sides = {order.side for order in orders}
    _require(sides in ({Side.BUY}, {Side.SELL}))
    buy = sides == {Side.BUY}
    lines = []
    for order in orders:
        isin = order.instrument_uid.rsplit(":", 1)[-1]
        _require(order.order_type is OrderType.LIMIT and order.limit_price is not None)
        _require(re.fullmatch(r"[A-Z0-9]{12}", isin))
        limit = format(order.limit_price, "f").replace(".", ",")
        bound = "до" if buy else "от"
        lines.append(f"{isin} ({order.quantity_units} шт. {bound} {limit}%)")
    return ("Покупаем " if buy else "Продаём ") + " и ".join(lines) + "?"


def register_question(store, proposal, *, turn_id, now):
    """Call before displaying a single actionable choice, never after the reply."""
    _require(isinstance(turn_id, str) and turn_id.strip() and len(turn_id) <= 128)
    _require(proposal.created_at <= now < proposal.expires_at)
    _require(store.active_unapproved_digests(now=now) == (proposal.digest,))
    question = question_for(proposal)
    path = store.root / "questions" / f"{proposal.digest}.json"
    binding = {
        "proposal": proposal.digest,
        "thread": _thread(),
        "turn": turn_id,
        "question_hash": _hash(question),
    }
    if path.exists():
        recorded = json.loads(path.read_text(encoding="utf-8"))
        _require(all(recorded.get(k) == v for k, v in binding.items()))
    else:
        store._atomic_json(path, {**binding, "issued": now.isoformat()}, exclusive=True)
    return question


def _extract_reply(store, proposal, context, now):
    thread = _thread()
    path = store.root / "questions" / f"{proposal.digest}.json"
    _require(path.is_file() and not path.is_symlink())
    binding = json.loads(path.read_text(encoding="utf-8"))
    _require(binding["thread"] == thread == context["thread"]["id"])
    _require(binding["proposal"] == proposal.digest)
    current, previous = context["turns"]
    _require(previous["status"] == "completed" and current["status"] == "inProgress")
    _require(previous["id"] == binding["turn"] and current["id"] != previous["id"])
    _require(not current.get("nextItemCursor") and not previous.get("error"))
    issued = datetime.fromisoformat(binding["issued"])
    _require(proposal.created_at <= issued <= now < proposal.expires_at)
    # The desktop reports turn times in whole Unix seconds.
    _require(
        previous["startedAt"]
        <= int(issued.timestamp())
        <= previous["completedAt"]
        <= current["startedAt"]
        <= int(now.timestamp())
    )
    _require(len(previous["items"]) >= 1)
    final = previous["items"][-1]
    _require(final["type"] == "agentMessage" and final["phase"] == "final_answer")
    question = question_for(proposal)
    text = final["text"].strip()
    _require(_hash(question) == binding["question_hash"])
    _require(text.splitlines()[-1].strip() == question)
    # Additional questions, including a choice between actions, are ambiguous.
    _require(unicodedata.normalize("NFKC", text).count("?") == 1)
    replies = [item for item in current["items"] if item["type"] == "userMessage"]
    _require(len(replies) == 1)
    reply = replies[0]
    _require(
        all(isinstance(x, str) and x.strip() for x in (current["id"], final["id"], reply["id"]))
    )
    _require(final["id"] != reply["id"])
    (part,) = reply["content"]
    _require(part["type"] == "text" and isinstance(part["text"], str))
    original = part["text"]
    normalized = unicodedata.normalize("NFKC", original).casefold().strip()
    _require(len(original) <= 100 and _AFFIRMATIVE.fullmatch(normalized))
    evidence = {
        "binding": binding,
        "question_id": final["id"],
        "display_hash": _hash(text),
        "reply_turn": current["id"],
        "reply_id": reply["id"],
        "reply": original,
    }
    return _hash(evidence)


def reply_evidence(store, proposal, context, now):
    try:
        return _extract_reply(store, proposal, context, now)
    except (AttributeError, IndexError, KeyError, OSError, TypeError, ValueError) as exc:
        raise ApprovalViolation("cannot verify direct reply to trade question") from exc
