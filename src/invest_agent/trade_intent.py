"""Verify a Codex interpretation, never infer assent from a word or a score.

The trusted chat adapter reads the full turn. It supplies the interpretation
separately from user content. This module cannot call a model or a broker.
"""

from .approval import ApprovalViolation


def verify_interpretation(decision, *, reference, message_id, proposal):
    """Accept only a complete, unqualified direction for all displayed orders."""
    required = {
        "reference",
        "message_id",
        "proposal_digest",
        "intent",
        "side",
        "scope",
        "changes",
        "conditions",
        "objections",
        "ambiguities",
    }
    if type(decision) is not dict or set(decision) != required:
        raise ApprovalViolation("missing or malformed contextual interpretation")
    if (
        decision["reference"] != reference
        or decision["message_id"] != message_id
        or decision["proposal_digest"] != proposal.digest
    ):
        raise ApprovalViolation("interpretation does not match the live reply and proposal")
    if decision["intent"] != "authorize" or decision["scope"] != "all_displayed_orders":
        raise ApprovalViolation("no explicit authorization of the full proposal")
    if any(decision[key] != [] for key in ("changes", "conditions", "objections", "ambiguities")):
        raise ApprovalViolation("reply requires review before any order")
    side = proposal.orders[0].side
    if decision["side"] != side.value or any(order.side is not side for order in proposal.orders):
        raise ApprovalViolation("interpretation does not match the trade direction")
