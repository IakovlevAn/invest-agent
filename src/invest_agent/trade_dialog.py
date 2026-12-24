"""Bind the conversational agent’s interpretation to an exact live trade question.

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
from .domain import InstrumentType, OrderType, Side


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
        if order.instrument_type is InstrumentType.FUND:
            whole, _, fraction = limit.partition(",")
            limit = f"{whole},{fraction.ljust(4, '0')} ₽ за пай"
        elif order.instrument_type is InstrumentType.STOCK:
            limit += " ₽ за акцию"
        else:
            limit += "%"
        lines.append(f"{isin} ({order.quantity_units} шт. {bound} {limit})")
    return ("Покупаем " if buy else "Продаём ") + " и ".join(lines) + "?"


def _latest_binding(store, proposal, now):
    """Follow append-only redisplays. Never fall back to an older answer on error."""
    digest = proposal.digest
    thread = _thread()
    expected = _hash(question_for(proposal))
    path = store.root / "questions" / f"{digest}.json"
    turns = set()
    previous = None
    issued = None
    while True:
        _require(path.is_file() and not path.is_symlink())
        record = json.loads(path.read_text(encoding="utf-8"))
        _require(record["proposal"] == digest and record["thread"] == thread)
        _require(record["question_hash"] == expected and record.get("previous") == previous)
        _require(record["turn"] not in turns)
        turns.add(record["turn"])
        stamp = datetime.fromisoformat(record["issued"])
        _require(proposal.created_at <= stamp <= now < proposal.expires_at)
        _require(issued is None or stamp > issued)
        issued = stamp
        previous = _hash(record)
        path = store.root / "questions" / f"{digest}.{previous}.next.json"
        _require(not path.is_symlink())
        if not path.exists():
            return record, turns, path


def register_question(store, proposal, *, turn_id, now, redisplay=False):
    """Call before displaying a single actionable choice, never after the reply."""
    _require(isinstance(turn_id, str) and turn_id.strip() and len(turn_id) <= 128)
    _require(proposal.created_at <= now < proposal.expires_at)
    _require(store.active_unapproved_digests(now=now) == (proposal.digest,))
    _require(not (store.root / "executions" / f"{proposal.digest}.json").exists())
    question = question_for(proposal)
    path = store.root / "questions" / f"{proposal.digest}.json"
    binding = {
        "proposal": proposal.digest,
        "thread": _thread(),
        "turn": turn_id,
        "question_hash": _hash(question),
    }
    _require(not path.is_symlink())
    if path.exists():
        recorded, turns, successor = _latest_binding(store, proposal, now)
        if recorded["turn"] != turn_id:
            _require(redisplay and turn_id not in turns)
            _require(now > datetime.fromisoformat(recorded["issued"]))
            # Exclusive creation also rejects two competing successors.
            store._atomic_json(
                successor,
                {**binding, "issued": now.isoformat(), "previous": _hash(recorded)},
                exclusive=True,
            )
    else:
        _require(not redisplay)
        store._atomic_json(path, {**binding, "issued": now.isoformat()}, exclusive=True)
    _require(_latest_binding(store, proposal, now)[0]["turn"] == turn_id)
    return question


def _extract_reply(store, proposal, context, now):
    thread = _thread()
    _require(not (store.root / "executions" / f"{proposal.digest}.json").exists())
    binding, _, _ = _latest_binding(store, proposal, now)
    _require(binding["thread"] == thread == context["thread"]["id"])
    _require(binding["proposal"] == proposal.digest)
    current, previous = context["turns"]
    _require(previous["status"] == "completed" and current["status"] == "inProgress")
    if previous["id"] != binding["turn"]:
        raise ApprovalViolation("trade question belongs to a different turn")
    _require(current["id"] != previous["id"])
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
    if not text or text.splitlines()[-1].strip() != question:
        raise ApprovalViolation("registered trade question missing from the final line")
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
    _require(original.strip() and len(original) <= 4000)
    _require(not current.get("error"))
    _require(
        not any(
            unicodedata.category(c) in {"Cf", "Cs"} or (not c.isprintable() and not c.isspace())
            for c in original
        )
    )
    evidence = {
        "binding": binding,
        "question_id": final["id"],
        "display_hash": _hash(final["text"]),
        "reply_turn": current["id"],
        "reply_id": reply["id"],
        "reply": original,
    }
    return evidence


def _verified_evidence(store, proposal, context, now):
    try:
        _require(store.active_unapproved_digests(now=now) == (proposal.digest,))
        return _extract_reply(store, proposal, context, now)
    except ApprovalViolation:
        raise
    except (AttributeError, IndexError, KeyError, OSError, TypeError, ValueError) as exc:
        raise ApprovalViolation("cannot verify direct reply to trade question") from exc


def review_reply(store, proposal, context, now):
    """Read-only reference for Codex. No inferred intent, no receipt, no transcript."""
    _require(type(context) is dict and set(context) == {"thread", "turns"})
    evidence = _verified_evidence(store, proposal, context, now)
    return {
        "reference": _hash(evidence),
        "proposal_digest": proposal.digest,
        "message_id": evidence["reply_id"],
        "expires_at": proposal.expires_at.isoformat(),
        "question": question_for(proposal),
    }


def reply_evidence(store, proposal, context, now):
    """Require the model's reading of the whole live reply, scoped to these terms."""
    from .trade_intent import verify_interpretation

    evidence = _verified_evidence(store, proposal, context, now)
    if set(context) != {"thread", "turns", "interpretation"}:
        raise ApprovalViolation("expected the two live turns and a separate interpretation")
    decision = context["interpretation"]
    verify_interpretation(
        decision,
        reference=_hash(evidence),
        message_id=evidence["reply_id"],
        proposal=proposal,
    )
    return _hash({"context": evidence, "interpretation": decision})
