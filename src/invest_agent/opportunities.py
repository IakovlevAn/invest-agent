"""Independently size alternatives for research. No approval or trading path."""

from datetime import datetime
from decimal import Decimal
from zoneinfo import ZoneInfo

from invest_agent.domain import Side
from invest_agent.manager import BondManagerDecision, ManagerAction

ZERO = Decimal(0)
# Example exclusion only. Configure private hold-only decisions locally.
OWNER_NO_SALE = frozenset({"RU000A000099"})


def early_reduction_review(report, pending, rows, *, now, max_age):
    """Flag inadequate compensation before a price stop. Never size or authorize sales."""
    results = []
    by_isin = {row["isin"]: row for row in rows}
    for held in report.decisions:
        ctx = held.contextual_review or {}
        level = ctx.get("protective_level") or {}
        mode = ctx.get("mode")
        # A pending owner exit, a completed tranche or an existing position plan
        # must not turn into a second, independent recommendation.
        if (
            held.isin in OWNER_NO_SALE
            or held.available_units <= 0
            or held.recommended_reduce_units
            or ctx.get("plan_completed")
            or ctx.get("position_plan")
            or level.get("hold_exception")
            or mode
            in {
                None,
                "OWNER_EXIT_PENDING",
                "OWNER_HOLD_EXCEPTION",
                "VERIFIED_DEFAULT",
                "ANALYST_EXIT",
                "ANALYST_PLAN",
                "EVIDENCE_CONFLICT",
            }
        ):
            continue
        signals = set(ctx.get("rating_signals", ()))
        # An active watch remains a reason to investigate. A past downgrade or
        # withdrawal needs its own recent release before it can prompt a fresh
        # early-reduction review, even if another agency just updated its rating.
        events = [
            event
            for event in ctx.get("rating_events", ())
            if event["code"] == "RATING_WATCH"
            or (event["code"] in {"RATING_DOWNGRADE", "RATING_WITHDRAWN"} and event["recent_30d"])
        ]
        reasons = sorted(
            {event["code"] for event in events} | (signals & {"RATING_WATCH", "SPECULATIVE_RATING"})
        )
        reasons += sorted(
            {
                fact["kind"]
                for fact in ctx.get("facts", ())
                if fact.get("status") == "verified"
                and fact.get("kind") in {"deterioration", "liquidity_pressure"}
            }
        )
        if mode in {"CREDIT_DETERIORATION", "PERSISTENT_DISLOCATION"}:
            reasons.append(mode)
        alternative = None
        if (
            held.duration_days
            and held.duration_days > 0
            and held.comparable_yield_percent is not None
            and held.broad_rating_band
            and held.broad_rating_band.value != "UNRATED"
            and held.emitter_id > 0
            and not ctx.get("face_value_changed")
            and not signals & {"RATING_DATA_UNAVAILABLE", "NO_CURRENT_RATING", "RATING_STALE"}
        ):
            alternatives = [
                alt
                for alt in report.new_bond_candidates
                if alt.bcs_availability_verified
                and alt.emitter_id > 0
                and alt.emitter_id != held.emitter_id
                and alt.emitter_id not in pending
                and alt.stress_loss_fraction < held.stress_loss_fraction
                and abs(alt.duration_days - held.duration_days) <= held.duration_days / 5
                and alt.isin in by_isin
                and not set(by_isin[alt.isin]["constraints"])
                & {"CATALOGUE_UNVERIFIED", "ISSUER_LIMIT", "STRESS_LIMIT", "ISSUER_REVIEW"}
            ]
            alternative = max(alternatives, default=None, key=lambda a: a.comparable_yield_percent)
        premium = None
        if alternative:
            premium = held.comparable_yield_percent - alternative.comparable_yield_percent
            if premium <= 0:
                reasons.append("NO_INDICATIVE_PREMIUM_FOR_HIGHER_STRESS")
        if not reasons:
            continue
        row = {
            "isin": held.isin,
            "triggers": reasons,
            "rating_events": events,
            "status": "CHECK_PARTIAL_REDUCTION_BEFORE_PRICE_STOP",
            "holding_yield_percent": (
                None
                if held.comparable_yield_percent is None
                else str(held.comparable_yield_percent)
            ),
            "next_coupon_date": ctx.get("next_coupon_date"),
            "alternative_isin": alternative.isin if alternative else None,
            "indicative_holding_premium_pp_annual": str(premium) if premium is not None else None,
            "additional_stress_pp": (
                str((held.stress_loss_fraction - alternative.stress_loss_fraction) * 100)
                if alternative
                else None
            ),
            "exit_quote": None,
        }
        if alternative:
            row["alternative_constraints"] = by_isin[alternative.isin]["constraints"]
        if (
            level.get("price_basis") == "BCS_FRESH_BID"
            and level.get("trading_is_open")
            and level.get("dirty_bid_rub_per_unit")
            and not level.get("limitations")
        ):
            try:
                observed = datetime.fromisoformat(level["bid_observed_at"])
                received = datetime.fromisoformat(level["quote_received_at"])
                zone = ZoneInfo("Europe/Moscow")
                if (
                    -5 <= (now - received).total_seconds() <= max_age
                    and observed.astimezone(zone).date() == now.astimezone(zone).date()
                    and (observed - received).total_seconds() <= 5
                    and (observed - now).total_seconds() <= 5
                ):
                    row["exit_quote"] = {
                        k: level.get(k)
                        for k in (
                            "dirty_bid_rub_per_unit",
                            "bid_yield_percent",
                            "bid_observed_at",
                        )
                    }
            except (TypeError, KeyError, ValueError):
                pass
        results.append(row)
    return results


def rotation_research(report, pending):
    """Find pairs worth researching even when today's cash cannot fund a switch."""
    pairs = []
    for current in report.decisions:
        context = current.contextual_review or {}
        if (
            current.isin in OWNER_NO_SALE
            or context.get("mode") != "NORMAL"
            or current.credit_warning
            or context.get("plan_completed")
            or context.get("position_plan")
            or current.action
            not in {ManagerAction.DO_NOT_ADD, ManagerAction.HOLD, ManagerAction.ADD_CANDIDATE}
            or not current.duration_days
            or current.duration_days <= 0
            or current.comparable_yield_percent is None
            or current.available_units <= 0
            or not current.broad_rating_band
            or current.broad_rating_band.value == "UNRATED"
        ):
            continue
        for alt in report.new_bond_candidates:
            if (
                not alt.bcs_availability_verified
                or alt.emitter_id in pending
                or current.emitter_id == alt.emitter_id
                or current.emitter_id in pending
                or alt.stress_loss_fraction > current.stress_loss_fraction
                or alt.comparable_yield_percent <= current.comparable_yield_percent
                or abs(alt.duration_days - current.duration_days) > current.duration_days / 5
            ):
                continue
            pairs.append(
                {
                    "held_isin": current.isin,
                    "alternative_isin": alt.isin,
                    "held_market_yield_percent": str(current.comparable_yield_percent),
                    "alternative_market_yield_percent": str(alt.comparable_yield_percent),
                    "yield_gap_pp": str(
                        alt.comparable_yield_percent - current.comparable_yield_percent
                    ),
                    "duration_gap_days": str(alt.duration_days - current.duration_days),
                    "stress_gap_pp": str(
                        (alt.stress_loss_fraction - current.stress_loss_fraction) * 100
                    ),
                    "status": "RESEARCH_ONLY_VERIFY_BID_ASK_CASHFLOWS_AND_CREDIT",
                }
            )
    return sorted(
        pairs,
        key=lambda p: (
            -Decimal(p["yield_gap_pp"]),
            abs(Decimal(p["duration_gap_days"])),
            p["held_isin"],
        ),
    )[:3]


def review_opportunities(report, checks, cash, policy, limits, *, now, max_age):
    """Reuse the preliminary BCS read, including candidates paused by portfolio risk."""
    urgent = [d for d in report.decisions if d.action is ManagerAction.URGENT_REVIEW]
    pending = {
        d.emitter_id
        for d in report.decisions
        if d.credit_warning
        or d.action in {ManagerAction.URGENT_REVIEW, ManagerAction.REDUCE_RISK}
        or (d.contextual_review and d.contextual_review["mode"] != "NORMAL")
    }
    quotes = {c.isin: c for c in checks if c.side is Side.BUY}
    complete = (
        report.managed_value_rub > 0
        and abs(sum((d.market_value_rub for d in report.decisions), ZERO) - report.bond_value_rub)
        <= Decimal("0.01")
        and all(
            d.broad_rating_band and d.broad_rating_band.value != "UNRATED" for d in report.decisions
        )
    )
    common = []
    if urgent:
        common.append("PORTFOLIO_REVIEW")
    if report.data_failures or not complete:
        common.append("INCOMPLETE_EVIDENCE")
    if any(d.recommended_reduce_units for d in report.decisions):
        common.append("REDUCTION_PENDING")
    rows, held = [], []
    additions = [
        d
        for d in report.decisions
        if d.action is ManagerAction.ADD_CANDIDATE
        and d.comparable_yield_percent is not None
        and d.duration_days is not None
    ]
    for candidate in (*report.new_bond_candidates, *additions):
        existing = isinstance(candidate, BondManagerDecision)
        q = quotes.get(candidate.isin)
        reasons = common.copy()
        row = {
            "isin": candidate.isin,
            "name": candidate.name if not existing else candidate.emitter_name,
            "origin": "HELD" if existing else "NEW",
            "market_yield_percent": str(candidate.comparable_yield_percent),
            "duration_days": str(candidate.duration_days),
            "constraints": reasons,
            "quote_at": q.quote_observed_at if q else None,
        }
        (held if existing else rows).append(row)
        if candidate.emitter_id in pending:
            reasons.append("ISSUER_REVIEW")
        if (
            not q
            or not q.broker_catalog_available
            or (not existing and not candidate.bcs_availability_verified)
        ):
            reasons.append("CATALOGUE_UNVERIFIED")
            continue
        if not q.trading_is_open or q.blockers:
            reasons.append("SESSION_OR_INSTRUMENT_UNAVAILABLE")
            continue
        try:
            quoted_at = datetime.fromisoformat(q.quote_observed_at)
            received_at = (
                datetime.fromisoformat(q.quote_received_at) if q.quote_received_at else quoted_at
            )
            age = (now - received_at).total_seconds()
            zone = ZoneInfo("Europe/Moscow")
            if (
                quoted_at.astimezone(zone).date() != now.astimezone(zone).date()
                or (quoted_at - received_at).total_seconds() > 5
                or (quoted_at - now).total_seconds() > 5
            ):
                age = None
        except (ValueError, TypeError):
            age = None
        if age is None or not -5 <= age <= max_age:
            reasons.append("NO_RECENT_QUOTE")
            continue
        if (
            not q.class_code
            or not q.lot_size
            or q.lot_size <= 0
            or not q.face_value
            or q.face_value <= 0
            or not q.offer
            or q.offer <= 0
            or q.accrued_interest is None
            or q.accrued_interest < 0
        ):
            reasons.append("NO_DIRTY_ASK")
            continue
        term = "T1" if q.class_code.startswith("TQ") else "T0"
        cost = (q.offer * q.face_value / 100 + q.accrued_interest) * q.lot_size
        row.update(
            settlement=term,
            units=q.lot_size,
            dirty_lot_rub=str(cost),
            ask_percent_of_face=str(q.offer),
            received_at=q.quote_received_at,
        )
        if getattr(q, "offer_yield_percent", None) is not None:
            row["ask_yield_percent"] = str(q.offer_yield_percent)
        if term not in cash:
            reasons.append("MISSING_SETTLEMENT_CASH")
        elif cost * Decimal("1.001") > (
            min(cash[term], report.cash_rub) - limits.minimum_cash_reserve_rub
        ):
            reasons.append("INSUFFICIENT_CASH")
        if not q.bid or not ZERO < q.bid <= q.offer:
            reasons.append("NO_RELIABLE_BID")
        else:
            spread = (q.offer - q.bid) * q.face_value * q.lot_size / 100
            row.update(
                round_trip_spread_rub=str(spread),
                round_trip_spread_percent=str(100 * spread / cost),
            )
        if not complete:
            continue
        peers = [d for d in report.decisions if d.emitter_id == candidate.emitter_id]
        sleeve = report.bond_value_rub + cost
        issuer = sum((d.market_value_rub for d in peers), ZERO) + cost
        added = candidate.stress_loss_fraction * cost
        issuer_loss = (
            sum((d.market_value_rub * d.stress_loss_fraction for d in peers), ZERO) + added
        )
        after = report.credit_stress_loss_rub + added
        cap = sleeve * limits.max_bond_issuer_share_after_add
        row.update(
            issuer_bond_share_after=str(issuer / sleeve),
            added_credit_stress_rub=str(added),
            credit_stress_after_rub=str(after),
            stress_share_managed_after=str(after / report.managed_value_rub),
        )
        if issuer > cap or issuer_loss > cap * policy.maximum_drawdown:
            reasons.append("ISSUER_LIMIT")
        if after > report.managed_value_rub * policy.maximum_drawdown:
            reasons.append("STRESS_LIMIT")
        # A pause can still have a priced contingency plan. Never count future
        # sales or add together competing plans using the same settlement cash.
        if set(reasons) - {"PORTFOLIO_REVIEW", "REDUCTION_PENDING"}:
            continue
        budget = min(cash[term], report.cash_rub) - limits.minimum_cash_reserve_rub
        upper = int(
            budget * limits.maximum_single_purchase_share_of_cash / (cost * Decimal("1.001"))
        )
        low = 1
        while low < upper:
            mid = (low + upper + 1) // 2
            extra = (mid - 1) * cost
            extra_loss = extra * candidate.stress_loss_fraction
            ceiling = (sleeve + extra) * limits.max_bond_issuer_share_after_add
            if (
                issuer + extra <= ceiling
                and issuer_loss + extra_loss <= ceiling * policy.maximum_drawdown
                and after + extra_loss <= report.managed_value_rub * policy.maximum_drawdown
            ):
                low = mid
            else:
                upper = mid - 1
        if upper < 1 or cost * low < limits.minimum_allocation_rub:
            reasons.append("ALLOCATION_LIMIT")
            continue
        row["standalone_capacity"] = {
            "conditional_on_review": bool(reasons),
            "max_units": low * q.lot_size,
            "dirty_rub": str(low * cost),
            "cash_after_buffer_rub": str(budget - low * cost * Decimal("1.001")),
            "issuer_share_after": str((issuer + (low - 1) * cost) / (sleeve + (low - 1) * cost)),
            "credit_stress_after_rub": str(after + (low - 1) * added),
        }
    queue = sorted(
        urgent,
        key=lambda d: (
            (d.contextual_review or {}).get("mode")
            not in {"VERIFIED_DEFAULT", "EVIDENCE_CONFLICT"},
            -(int(((d.contextual_review or {}).get("protective_level") or {}).get("level", 0))),
            -d.market_value_rub * d.stress_loss_fraction,
            d.isin,
        ),
    )
    return {
        "as_of": now.isoformat(),
        "baseline": "hold current assets and cash",
        "urgent_reviews": len(urgent),
        "global_constraints": common,
        "new_issue_comparisons": rows,
        "held_issue_comparisons": held,
        "rotation_research": rotation_research(report, pending),
        "early_reduction_review": early_reduction_review(
            report,
            pending,
            rows,
            now=now,
            max_age=max_age,
        ),
        "review_queue": [
            {
                "isin": d.isin,
                "mode": (d.contextual_review or {}).get("mode", "CREDIT_CHECK"),
                "stress_rub": str(d.market_value_rub * d.stress_loss_fraction),
                "next_coupon_date": (d.contextual_review or {}).get("next_coupon_date"),
            }
            for d in queue
        ],
        "cash_watch": [row for row in report.cash_watch if row["emitter_id"] not in pending],
        "limitations": [
            "Early reduction flags require primary evidence and same-horizon net cash flows. "
            "Stress differences are not expected losses. No automatic exit or tranche size.",
            "Each capacity is a standalone upper bound, "
            "not an order, size recommendation or basket.",
            "Rotation pairs compare indications within 20% duration, "
            "before execution costs and taxes.",
            "Cash uses the smaller of current and settlement balances with a 0.1% fee buffer.",
            "Constant managed value at entry cost. No depth, fees, taxes or future price assumed.",
            "Spread is immediate quoted friction. "
            "MOEX yield is not a forecast or yield at BCS ask.",
        ],
    }
