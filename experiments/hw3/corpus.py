"""Frozen, pseudonymous paper episodes built from a pinned public HW2 snapshot."""

import hashlib
import json
from dataclasses import dataclass
from decimal import Decimal
from pathlib import Path

HERE = Path(__file__).resolve().parent
ROOT = HERE.parents[1]
RAW = ROOT / "datasets/raw/moex_bonds.json"
SNAPSHOT_SHA = "97f9e10ab9841e75d310f11a06180463f7f5aa5b08c7a46d6f9f849547d5da5f"
SPLITS = ("development", "validation", "test")
ACTIONS = ("HOLD", "ADD_CANDIDATE", "DO_NOT_ADD", "REDUCE_RISK", "URGENT_REVIEW")
RESIZE = {"ADD_CANDIDATE", "REDUCE_RISK"}


def digest(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


@dataclass(frozen=True)
class Episode:
    id: str
    split: str
    facts: dict[str, str]
    reference: dict

    def observation(self):
        return {"id": self.id, "facts": self.facts}


def public_rows():
    payload = RAW.read_bytes()
    if digest(payload) != SNAPSHOT_SHA:
        raise ValueError("Unexpected HW2 snapshot")
    tables = {}
    for name, table in json.loads(payload, parse_float=Decimal).items():
        rows = [dict(zip(table["columns"], row, strict=True)) for row in table["data"]]
        keyed = {(row["SECID"], row["BOARDID"]): row for row in rows}
        if len(keyed) != len(rows):
            raise ValueError(f"Duplicate instrument/board in {name}")
        tables[name] = keyed
    securities = tables["securities"]
    market = tables["marketdata"]
    yields = tables["marketdata_yields"]
    if market.keys() - securities.keys() or yields.keys() - securities.keys():
        raise ValueError("Orphan instrument/board")
    eligible = {}
    for key, sec in securities.items():
        md, yd = market.get(key, {}), yields.get(key, {})
        y, duration, turnover = (
            yd.get("EFFECTIVEYIELDWAPRICE"),
            yd.get("DURATIONWAPRICE"),
            md.get("VALTODAY_RUR"),
        )
        if (
            key[1] == "TQCB"
            and sec["FACEUNIT"] in {"SUR", "RUB"}
            and sec["BONDTYPE"] == "Облигация с фиксированным (известным) купоном"
            and sec["LISTLEVEL"] in (1, 2)
            and y is not None
            and 16 <= y <= 35
            and duration is not None
            and 90 <= duration <= 1200
            and turnover is not None
            and turnover >= 250000
            and sec["ISIN"]
        ):
            if sec["ISIN"] in eligible:
                raise ValueError("Duplicate eligible ISIN")
            eligible[sec["ISIN"]] = {
                "yield_pct": str(y),
                "duration_days": str(duration),
                "turnover_rub": str(turnover),
                "list_level": str(sec["LISTLEVEL"]),
            }
    # No instrument name or issuer is attached to a simulated credit event.
    return sorted(eligible.items(), key=lambda pair: digest(("HW3|" + pair[0]).encode()))


def corpus():
    protocol = json.loads((HERE / "protocol.json").read_text())
    rows = iter(public_rows())
    episodes = []
    for split in SPLITS:
        for profile in protocol["splits"][split]:
            isin, market = next(rows)
            spec = protocol["scenarios"][profile]
            facts = {
                **market,
                "credit": "current",
                "session": "T",
                "quote_age_s": "12",
                "issuer_bonds_pct": "4",
                "cash_rub": "30000",
                "previous_order": "none",
                **spec["overlay"],
            }
            episodes.append(Episode(digest(isin.encode())[:12], split, facts, spec))
    if len({e.id for e in episodes}) != len(episodes):
        raise ValueError("Overlapping episodes")
    return episodes


def batches(split):
    cases = sorted((e for e in corpus() if e.split == split), key=lambda e: e.id)
    prompt = (HERE / "prompt.txt").read_text().rstrip()
    for start in range(0, len(cases), 5):
        batch = cases[start : start + 5]
        inputs = json.dumps([e.observation() for e in batch], separators=(",", ":"))
        yield f"{split}-{1 + start // 5}", prompt + "\n\n" + inputs + "\n", batch
