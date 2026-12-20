"""Append one decision per accepted daily archive. No mutable trading state."""

from __future__ import annotations

import hashlib
import re
from datetime import date, datetime, timedelta
from pathlib import Path

from .history import MOSCOW, decode, encoded, private_write, timestamp

VERSION = 1
RESULTS = {"supported", "refuted", "unknown"}
SENSITIVE = re.compile(
    r"(?i)(?:bearer\s+|authorization\s*[:=]|(?:token|secret|password|api[_-]?key)\s*[:=]"
    r"|(?:y[01]_|t[01]_|AQAD-)[A-Za-z0-9_-]{10,}"
    r"|https?://(?!(?:www\.)?cbr\.ru/press/pr/\?file=[\w.-]+\.htm(?:[\s)]|$))\S*[?#])"
)


def scope_id(source):
    account = source.get("account_ref")
    if not isinstance(account, str) or not account.strip():
        raise ValueError("Missing portfolio identity")
    return hashlib.sha256(account.encode()).hexdigest()


def _text(value):
    if (
        not isinstance(value, str)
        or not value.strip()
        or len(value) > 1600
        or SENSITIVE.search(value)
    ):
        raise ValueError("Invalid private decision text")
    return value.strip()


def validate_note(note, paper, today):
    """The note can describe a decision, never alter prices, mode or quantities."""
    keys = {"thesis", "alternative", "invalidate_if", "check_on", "reviews"}
    if not isinstance(note, dict) or set(note) != keys:
        raise ValueError("Unexpected decision fields")
    check = date.fromisoformat(_text(note["check_on"]))
    if not today < check <= today + timedelta(days=366):
        raise ValueError("Decision requires a future review within one year")
    if not isinstance(note["reviews"], list):
        raise ValueError("Invalid reviews")
    due = {item["id"] for item in paper.get("due", [])}
    reviews = []
    for review in note["reviews"]:
        if not isinstance(review, dict) or set(review) != {"id", "result", "evidence"}:
            raise ValueError("Invalid review")
        if _text(review["id"]) not in due or _text(review["result"]) not in RESULTS:
            raise ValueError("Review is not due, is duplicated or has an invalid outcome")
        due.remove(review["id"])
        reviews.append({**review, "evidence": _text(review["evidence"])})
    if due:
        raise ValueError("Each due thesis needs an outcome or an explicit reason for missing data")
    return {
        "thesis": _text(note["thesis"]),
        "alternative": _text(note["alternative"]),
        "invalidate_if": _text(note["invalidate_if"]),
        "check_on": check.isoformat(),
        "reviews": reviews,
    }


def save_decision(directory: Path, source, digest, note):
    paper = source["paper"]
    observed = timestamp(source["portfolio_as_of"])
    today = observed.astimezone(MOSCOW).date()
    decision = validate_note(note, paper, today)
    entry = {
        "schema_version": VERSION,
        "id": digest,
        "scope": scope_id(source),
        "observed_at": observed.isoformat(),
        "primary_action": source.get("primary_action"),
        "constraints": source["opportunity_review"].get("global_constraints", []),
        "paper_version": paper["version"],
        "trial": paper.get("trial"),
        "outcome": paper.get("outcome"),
        **decision,
    }
    data = encoded(entry)
    private_write(directory / "decision.json", data)
    return hashlib.sha256(data).hexdigest()


def verified_decision(directory, run):
    """Verify both immutable files and their link to this account and observation."""
    note = directory / "decision.json"
    snapshot = directory / "recommendation.json"
    if any(p.is_symlink() or not p.is_file() for p in (snapshot, note)):
        raise ValueError("Missing private decision or source")
    raw = note.read_bytes()
    original = snapshot.read_bytes()
    if hashlib.sha256(raw).hexdigest() != run.get("decision_sha256") or hashlib.sha256(
        original
    ).hexdigest() != run.get("recommendation_sha256"):
        raise ValueError("Decision integrity check failed")
    row = decode(raw)
    source = decode(original)
    if (
        row.get("schema_version") != VERSION
        or row.get("id") != run["recommendation_sha256"]
        or row.get("scope") != scope_id(source)
        or timestamp(row.get("observed_at")) != timestamp(run.get("observed_at"))
        or timestamp(row.get("observed_at")) != timestamp(source.get("portfolio_as_of"))
    ):
        raise ValueError("Decision does not match the accepted run")
    return row


def read_prior(root: Path, source, as_of: datetime):
    """Only accepted, hash-bound observations strictly before this decision."""
    scope = scope_id(source)
    rows = []
    for path in sorted(root.glob("*/run.json")):
        if path.is_symlink() or path.parent.is_symlink():
            continue
        note_path = path.with_name("decision.json")
        manifest = path.read_bytes()
        # Legacy observations have no journal. A lost journal must not reset a trial.
        if not note_path.exists() and b'"decision_sha256"' not in manifest:
            continue
        run = decode(manifest)
        if run.get("status") != "success":
            continue
        row = verified_decision(path.parent, run)
        if row["scope"] != scope:
            continue
        at = timestamp(row["observed_at"])
        if at < as_of:
            rows.append((at, row))
    rows.sort(key=lambda item: item[0])
    seen, reviewed = set(), set()
    for _, row in rows:
        if row["id"] in seen:
            raise ValueError("Duplicate daily decision")
        seen.add(row["id"])
        reviewed.update(r["id"] for r in row["reviews"])
    today = as_of.astimezone(MOSCOW).date()
    due = [
        {
            key: row[key]
            for key in ("id", "observed_at", "thesis", "alternative", "invalidate_if", "check_on")
        }
        for _, row in rows
        if row["id"] not in reviewed and date.fromisoformat(row["check_on"]) <= today
    ]
    last = rows[-1][1] if rows else None
    return due, last
