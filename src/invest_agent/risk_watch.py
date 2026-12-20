"""Intraday read-only monitor. Full issuer analysis is done on material alerts."""

from __future__ import annotations

from datetime import UTC, datetime

from invest_agent.asset_dynamics import PortfolioAssetDynamicsAnalyzer
from invest_agent.bond_report import BondPortfolioEnricher
from invest_agent.channel_watch import poll_channels
from invest_agent.domain import InstrumentType
from invest_agent.local_state import load_state, save_state, state_lock
from invest_agent.market.moex import MoexIssClient
from invest_agent.protection import ProtectionPolicy, run_protection
from invest_agent.risk_context import load_review_evidence


def protective_inputs(snapshot, bcs, token, bonds, dynamics, policy_file, root):
    isins = tuple(r.moex.facts.isin for r in bonds.positions)
    instruments = bcs.fetch_instruments_by_isins(token, isins) if isins else ()
    pairs = tuple((i.ticker, i.primary_board) for i in instruments)
    quotes = bcs.fetch_quotes(token, pairs) if pairs else ()
    evidence, gaps = load_review_evidence(root / "state" / "risk-review.json", snapshot.as_of)
    if evidence.get("load_failed"):
        # A corrupt owner-sale marker must not allow a duplicate sale.
        return {
            "observed_at": snapshot.as_of.isoformat(),
            "alerts": [],
            "new_alerts": [],
            "limitations": gaps,
            "status": "EVIDENCE_FAILURE",
        }
    result = run_protection(
        snapshot,
        bonds,
        dynamics,
        quotes,
        instruments,
        ProtectionPolicy.from_toml(policy_file),
        root,
        {x["isin"] for x in evidence["owner_exits"]},
    )
    if gaps:
        result = {**result, "limitations": [*result.get("limitations", []), *gaps]}
    return result


def run_watch(session, bcs, policy_file, root, *, moex=None, channel_transport=None):
    """One monitored read cycle; scheduler owns the cadence, never a sleep loop."""
    with state_lock(root / "state" / "risk-watch.lock", timeout=1):
        moex = moex or MoexIssClient()
        bonds = BondPortfolioEnricher(moex).enrich(session.snapshot)
        dynamics = PortfolioAssetDynamicsAnalyzer(moex).analyze(session.snapshot, bonds)
        protection = protective_inputs(
            session.snapshot, bcs, session.access_token, bonds, dynamics, policy_file, root
        )
        channels = poll_channels(bonds, root, now=datetime.now(UTC), transport=channel_transport)
        state = load_state(root / "state" / "risk-watch-latest.json")
        failures = [f"MOEX {x.ticker}/{x.stage}" for x in bonds.failures]
        failures.extend(dynamics.failures)
        failures.extend(protection.get("limitations", []))
        expected = sum(
            1 for p in session.snapshot.positions if p.instrument_type is InstrumentType.BOND
        )
        if len(bonds.positions) != expected:
            failures.append("Покрытие облигаций неполное")
        new_failure = bool(failures) and failures != state.get("failures")
        recovered = not failures and bool(state.get("failures"))
        result = {
            "schema_version": 1,
            "observed_at": session.snapshot.as_of.isoformat(),
            "checked_at": datetime.now(UTC).isoformat(),
            "status": "DEGRADED" if failures else "OK",
            "protection": protection,
            "channels": channels,
            "failures": failures,
            "new_failure": new_failure,
            "recovered": recovered,
            "needs_attention": bool(
                protection["new_alerts"] or channels["new_signals"] or new_failure or recovered
            ),
            "orders_created": False,
            "trade_authorization": False,
        }
        pending = state.get("pending_notices", [])
        if result["needs_attention"]:
            pending.append(
                {
                    "checked_at": result["checked_at"],
                    "price_alerts": protection["new_alerts"],
                    "channel_signals": channels["new_signals"],
                    "new_failure": new_failure,
                    "recovered": recovered,
                    "failures": failures if new_failure else [],
                }
            )
        result["pending_notices"] = pending
        result["needs_attention"] = bool(pending)
        save_state(root / "state" / "risk-watch-latest.json", result)
        return result


def acknowledge_watch(root, checked_at):
    """Acknowledge only a completed observed batch, never later concurrent alerts."""
    cutoff = datetime.fromisoformat(checked_at)
    if cutoff.tzinfo is None or cutoff > datetime.now(UTC):
        raise ValueError("Invalid monitor acknowledgement time")
    with state_lock(root / "state" / "risk-watch.lock", timeout=1):
        path = root / "state" / "risk-watch-latest.json"
        state = load_state(path)
        state["pending_notices"] = [
            n
            for n in state.get("pending_notices", [])
            if datetime.fromisoformat(n["checked_at"]) > cutoff
        ]
        state["needs_attention"] = bool(state["pending_notices"])
        state["acknowledged_through"] = checked_at
        save_state(path, state)
        return {"pending_batches": len(state["pending_notices"]), "orders_created": False}
