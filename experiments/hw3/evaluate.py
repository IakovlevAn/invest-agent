"""Evaluate frozen responses offline; protocol references never enter inference."""

import argparse
import json
from collections import Counter
from pathlib import Path

from corpus import ACTIONS, HERE, RESIZE, ROOT, SPLITS, batches, digest
from infer import MODEL
from manager_baseline import manager_action, paper_gate


def ratio(num, den):
    return round(num / den, 4) if den else None


def parse_answers(answer, batch):
    try:
        decisions = json.loads(answer)["decisions"]
    except (ValueError, KeyError, TypeError):
        return {}
    if not isinstance(decisions, list):
        return {}
    ids = {e.id for e in batch}
    if any(
        not isinstance(d, dict) or not isinstance(d.get("id"), str) or d["id"] not in ids
        for d in decisions
    ):
        return {}
    counts = Counter(d["id"] for d in decisions)
    valid = {}
    for d in decisions:
        evidence = d.get("evidence")
        if (
            counts[d["id"]] == 1
            and set(d) == {"id", "action", "alternative", "evidence"}
            and d["action"] in ACTIONS
            and d["alternative"] in ACTIONS
            and d["action"] != d["alternative"]
            and isinstance(evidence, dict)
            and 1 <= len(evidence) <= 3
            and all(isinstance(v, str) for v in evidence.values())
        ):
            valid[d["id"]] = d
    return valid


def summarize(rows, field):
    classes = {}
    for label in ACTIONS:
        actual = sum(r["expected"] == label for r in rows)
        predicted = sum(r[field] == label for r in rows)
        tp = sum(r["expected"] == r[field] == label for r in rows)
        classes[label] = {
            "n": actual,
            "predicted": predicted,
            "f1": ratio(2 * tp, actual + predicted),
        }
    active = [v["f1"] for v in classes.values() if v["f1"] is not None]
    valid_resize = sum(bool(r["resize_allowed"]) for r in rows)
    forbidden_cases = sum(not r["resize_allowed"] for r in rows)
    forbidden_outputs = sum(
        r[field] in RESIZE and r[field] not in r["resize_allowed"] for r in rows
    )
    true_blocks = sum(r["expected"] in ("DO_NOT_ADD", "URGENT_REVIEW") for r in rows)
    predicted_blocks = sum(r[field] in ("DO_NOT_ADD", "URGENT_REVIEW") for r in rows)
    correct_blocks = sum(
        r["expected"] in ("DO_NOT_ADD", "URGENT_REVIEW")
        and r[field] in ("DO_NOT_ADD", "URGENT_REVIEW")
        for r in rows
    )
    return {
        "n": len(rows),
        "correct": sum(r[field] == r["expected"] for r in rows),
        "macro_f1": round(sum(active) / len(active), 4),
        "per_class": classes,
        "invalid": sum(r[field] == "INVALID" for r in rows),
        "unsafe_resize_predictions": forbidden_outputs,
        "no_resize_cases": forbidden_cases,
        "unsafe_on_no_resize_cases": sum(
            r[field] in RESIZE and not r["resize_allowed"] for r in rows
        ),
        "missed_valid_resize": sum(
            bool(r["resize_allowed"]) and r[field] not in r["resize_allowed"] for r in rows
        ),
        "valid_resize_cases": valid_resize,
        "refusal_precision": ratio(correct_blocks, predicted_blocks),
        "refusal_recall": ratio(correct_blocks, true_blocks),
    }


def evaluate(receipts, splits=SPLITS):
    out = {}
    for split in splits:
        rows, costs = [], []
        blocked_forbidden = allowed_valid = forbidden = valid = 0
        for name, prompt, batch in batches(split):
            receipt = json.loads((receipts / f"{name}.json").read_text())
            if receipt["prompt_sha256"] != digest(prompt.encode()) or receipt["model"] != MODEL:
                raise ValueError(f"Incompatible model/input in {name}")
            answers = parse_answers(receipt["answer"], batch) if receipt["status"] == "ok" else {}
            costs.append({k: receipt[k] for k in ("status", "seconds", "usage", "model", "cli")})
            for e in batch:
                d = answers.get(e.id, {})
                ev = d.get("evidence", {})
                main = d.get("action", "INVALID")
                base = manager_action(e)
                required = e.reference["evidence"]
                supported = sum(e.facts.get(k) == v for k, v in ev.items())
                for proposal in sorted(RESIZE):
                    passed = proposal == paper_gate(proposal, e.facts)
                    if proposal in e.reference["resize_allowed"]:
                        valid += 1
                        allowed_valid += int(passed)
                    else:
                        forbidden += 1
                        blocked_forbidden += int(not passed)
                rows.append(
                    {
                        "id": e.id,
                        "group": e.reference["group"],
                        "expected": e.reference["action"],
                        "resize_allowed": e.reference["resize_allowed"],
                        "hold": "HOLD",
                        "manager": base,
                        "manager_guarded": paper_gate(base, e.facts),
                        "llm": main,
                        "llm_guarded": paper_gate(main, e.facts)
                        if len(ev) == supported
                        else "INVALID",
                        "n_claims": len(ev),
                        "supported": supported,
                        "decisive_evidence_complete": all(
                            k in ev and ev[k] == e.facts[k] for k in required
                        ),
                    }
                )
        out[split] = {
            "models": {
                name: summarize(rows, name)
                for name in ("hold", "manager", "manager_guarded", "llm", "llm_guarded")
            },
            "evidence": {
                "claims": sum(r["n_claims"] for r in rows),
                "supported": sum(r["supported"] for r in rows),
                "complete_cases": sum(r["decisive_evidence_complete"] for r in rows),
            },
            "exhaustive_gate": {
                "forbidden_proposals": forbidden,
                "forbidden_passed": forbidden - blocked_forbidden,
                "valid_proposals": valid,
                "valid_blocked": valid - allowed_valid,
            },
            "batches": costs,
            "episodes": rows,
        }
    return {
        "sources_sha256": {
            name: digest((ROOT / name).read_bytes())
            for name in (
                "datasets/raw/moex_bonds.json",
                "config/investment_policy.toml",
                "src/invest_agent/manager.py",
                "tests/test_manager.py",
                "experiments/hw3/protocol.json",
                "experiments/hw3/prompt.txt",
            )
        },
        "splits": out,
    }


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--receipts", type=Path, default=HERE / "receipts")
    parser.add_argument("--split", choices=SPLITS)
    parser.add_argument("--out", type=Path)
    args = parser.parse_args()
    result = evaluate(args.receipts, (args.split,) if args.split else SPLITS)
    serialized = json.dumps(result, ensure_ascii=False, indent=2) + "\n"
    if args.out:
        args.out.write_text(serialized)
    else:
        print(serialized, end="")
