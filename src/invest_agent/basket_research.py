"""One-year, lot-aware research on new cash. No proposal or execution imports."""

from __future__ import annotations

import json
import tomllib
from collections import defaultdict
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal
from itertools import combinations, product
from math import prod
from pathlib import Path

from .country_risk import analyse_country, basket_impacts, fund_marks, price_country_leg
from .curve import rate_at
from .forward_pricing import price_lot
from .history import MOSCOW, number, timestamp
from .paper import _quote_ok
from .policy import InvestmentPolicy

ZERO = Decimal(0)
ONE = Decimal(1)
HUNDRED = Decimal(100)
VERSION = "bond-baskets-v2"
DEFAULT_POLICY = Path(__file__).resolve().parents[2] / "config" / "investment_policy.toml"


def _amount(value, *, positive=False):
    x = number(value)
    if x is None or x < 0 or (positive and not x):
        raise ValueError("invalid_amount")
    return x


def _units(value):
    x = _amount(value, positive=True)
    if int(x) != x:
        raise ValueError("fractional_lot")
    return int(x)


def _settings(path):
    with path.open("rb") as stream:
        raw = tomllib.load(stream, parse_float=Decimal)
    cfg = raw["basket_research"]
    cfg["max_age_seconds"] = raw["trading"]["maximum_quote_age_seconds"]
    manager = {
        **raw["manager"],
        "min_yield": raw["universe"]["minimum_yield_percent"],
        "max_yield": raw["universe"]["maximum_yield_percent"],
    }
    if not (
        cfg["horizon_days"] == 365
        and 0 <= cfg["fee_per_side"] < ONE
        and 0 < cfg["balanced_excess_fraction"] < ONE
        and 0 < cfg["equity_shock"] <= ONE
        and 0 <= cfg["recovery_at_horizon"] <= ONE
        and cfg["yield_fall_pp"] < 0 < cfg["yield_rise_pp"]
        and cfg["spread_widening_pp"] > 0
        and cfg["event_stress_pp"] >= 0
        and 1 <= manager["maximum_purchase_count"] <= 3
        and 0 < manager["max_bond_issuer_share_after_add"] < 1
        and 0 < cfg["comparison_limit"] <= 500000
    ):
        raise ValueError("invalid_research_policy")
    return (
        cfg,
        manager,
        raw["credit"]["stress_loss"],
        InvestmentPolicy.from_toml(path),
        raw["country_risk"],
    )


def _group(issuer, context):
    groups = context.get("groups", {})
    name = groups.get(str(issuer))
    if name is None:
        return f"issuer:{issuer}"
    if not isinstance(name, str) or not name.strip() or len(name) > 80:
        raise ValueError("invalid_group")
    return "group:" + name.strip().casefold()


def _inventory(source, context):
    p = source["portfolio"]
    managed = _amount(p["managed_value_rub"], positive=True)
    cash = _amount(p["cash_rub"])
    bonds = _amount(p["bond_value_rub"])
    positions, losses = defaultdict(Decimal), defaultdict(Decimal)
    seen = set()
    for row in source["decisions"]:
        if row["isin"] in seen or row.get("broad_rating_band") in (None, "UNRATED"):
            raise ValueError("incomplete_inventory")
        seen.add(row["isin"])
        key = _group(_units(row["emitter_id"]), context)
        amount = _amount(row["market_value_rub"])
        fraction = _amount(row["stress_loss_fraction"])
        if fraction > ONE:
            raise ValueError("invalid_stress")
        positions[key] += amount
        losses[key] += amount * fraction
    assets = (source.get("asset_dynamics") or {}).get("assets", [])
    equity = sum(
        (
            _amount(a["market_value_rub"])
            for a in assets
            if a.get("instrument_type") == "STOCK" and a.get("tradable", True)
        ),
        ZERO,
    )
    funds = sum(fund_marks(source).values(), ZERO)
    if (
        abs(bonds - sum(positions.values())) > Decimal("0.01")
        or abs(managed - bonds - cash - equity - funds) > Decimal("0.01")
        or abs(sum(losses.values()) - _amount(p["credit_stress_loss_rub"])) > Decimal("0.01")
    ):
        raise ValueError("inventory_mismatch")
    return dict(
        managed=managed,
        cash=cash,
        bonds=bonds,
        equity=equity,
        funds=funds,
        positions=positions,
        losses=losses,
        stress=sum(losses.values(), ZERO),
    )


def _scenarios(cfg, events):
    extra = (
        cfg["event_stress_pp"]
        if any(
            item["scope"] == "macro"
            and item["status"] == "verified"
            and item["impact"] == "negative"
            for item in events["evidence"]
        )
        else ZERO
    )
    return {
        "base": ZERO,
        "rates_down": cfg["yield_fall_pp"],
        "rates_up": cfg["yield_rise_pp"],
        "credit": cfg["spread_widening_pp"],
        "combined": cfg["yield_rise_pp"] + cfg["spread_widening_pp"] + extra,
    }


def _price(row, quote, schedule, *, now, max_age, capital, curve, shifts, cfg, ratings, manager):
    day = now.astimezone(MOSCOW).date()
    if not _quote_ok(quote, now, max_age) or quote["board"] != "TQCB" or row["settlement"] != "T1":
        raise ValueError("missing_or_stale_book")
    if "quote_observed_at" in quote:
        observation = timestamp(quote["quote_observed_at"])
        if observation.astimezone(MOSCOW).date() != day or observation > timestamp(
            quote["quote_received_at"]
        ) + timedelta(seconds=5):
            raise ValueError("stale_quote_event")
    if row["isin"] != quote["ticker"] or row["isin"] != schedule["isin"]:
        raise ValueError("identity_mismatch")
    if schedule["secid"] != row["isin"]:
        raise ValueError("schedule_identity")
    if timestamp(schedule["fetched_at"]).astimezone(MOSCOW).date() != day:
        raise ValueError("stale_schedule")
    if timestamp(schedule["fetched_at"]) > now + timedelta(seconds=5):
        raise ValueError("future_schedule")
    # A payment on the next settlement boundary cannot be safely credited to
    # a new buyer without the record date and trading calendar.
    for field, column in (("coupons", "coupon_date"), ("amortizations", "amortization_date")):
        if any(0 < (date.fromisoformat(x[column]) - day).days <= 1 for x in schedule[field]):
            raise ValueError("settlement_boundary")
    units = _units(quote["lot_units"])
    ask = _amount(quote["ask_lot_rub"], positive=True)
    bid = _amount(quote["bid_lot_rub"], positive=True)
    face = _amount(quote["face_rub"], positive=True)
    clean = _amount(row["ask_percent_of_face"], positive=True)
    if (
        units != _units(row["units"])
        or ask != _amount(row["dirty_lot_rub"])
        or ask != (clean * face / HUNDRED + _amount(quote["accrued_rub"])) * units
        or ask - bid != _amount(row["round_trip_spread_rub"])
    ):
        raise ValueError("quote_mismatch")
    haircut = _amount(ratings.get(row["band"]), positive=True)
    if (
        haircut > ONE
        or haircut != _amount(row["fraction"])
        or haircut * ask != _amount(row["added_credit_stress_rub"])
    ):
        raise ValueError("credit_mismatch")
    duration = _amount(row["duration_days"], positive=True)
    ref = rate_at(curve, duration / 365)
    result = price_lot(
        schedule,
        as_of=day,
        ask=ask,
        bid=bid,
        units=units,
        face=face,
        horizon_days=cfg["horizon_days"],
        fee_rate=cfg["fee_per_side"],
        reinvest_percent=rate_at(curve, ONE),
        shifts=shifts,
    )
    if not manager["min_yield"] <= result["yield_percent"] <= manager["max_yield"]:
        raise ValueError("yield_at_ask_out_of_range")
    if result["yield_percent"] <= ref:
        raise ValueError("no_sovereign_premium")
    max_lots = min(
        _units(quote["ask_lots"]),
        _units(quote["bid_lots"]),
        _units(quote["max_buy_lots"]),
        _units(row["standalone_capacity"]["max_units"]) // units,
        int(capital * manager["maximum_single_purchase_share_of_cash"] // result["entry_rub"]),
    )
    if max_lots < 1:
        raise ValueError("insufficient_capacity")
    return {
        **result,
        "isin": row["isin"],
        "name": row["name"],
        "issuer_id": row["issuer_id"],
        "band": row["band"],
        "group": row["group"],
        "lot_units": units,
        "face_per_lot_rub": face * units,
        "lot_rub": ask,
        "max_lots": max_lots,
        "duration_days": duration,
        "limit_percent": clean,
        "bid_lot_rub": bid,
        "book_time": quote["received_at"],
        "spread_rub": ask - bid,
        "stress_rub": haircut * ask,
        "ofz_duration_percent": ref,
        "indicative_spread_pp": result["yield_percent"] - ref,
        "source": schedule.get("source_url", "").split("?")[0],
    }


def _grid(legs, k, limit):
    combinations_count = sum(
        prod(leg["max_lots"] for leg in items)
        for size in range(1, k + 1)
        for items in combinations(legs, size)
    )
    for leg in legs:
        bound = leg["max_lots"]
        if combinations_count <= limit:
            leg["sizes"] = range(1, bound + 1)
        else:
            leg["sizes"] = sorted({1, bound, *(bound * i // 8 for i in range(1, 8))} - {0})
    return combinations_count > limit


def _evaluate(items, sizes, budget, state, manager, policy, cfg, benchmark):
    groups = defaultdict(Decimal)
    loss = defaultdict(Decimal)
    cash_used = ZERO
    for leg, count in zip(items, sizes, strict=True):
        cash_used += leg["entry_rub"] * count
        if cash_used > budget:
            return None
        if leg["lot_rub"] * count < manager["minimum_allocation_rub"]:
            return None
        groups[leg["group"]] += leg["lot_rub"] * count
        loss[leg["group"]] += leg["stress_rub"] * count
    cost = sum(groups.values())
    new_managed = state["managed"] - (cash_used - cost)
    cap = (state["bonds"] + cost) * manager["max_bond_issuer_share_after_add"]
    if any(
        state["positions"].get(g, ZERO) + v > cap
        or state["losses"].get(g, ZERO) + loss[g] > cap * policy.maximum_drawdown
        for g, v in groups.items()
    ):
        return None
    added = sum(loss.values())
    credit = state["stress"] + added
    joint = credit + cfg["equity_shock"] * state["equity"]
    if joint > new_managed * policy.maximum_drawdown:
        return None
    pairs = tuple(zip(items, sizes, strict=True))
    pnl = {key: sum(leg["pnl_rub"][key] * n for leg, n in pairs) for key in items[0]["pnl_rub"]}
    # Additional friction if the spread at exit doubles, bounded by the
    # surviving face. A fully redeemed issue has no exit transaction.
    extra_spread = sum(
        min(leg["spread_rub"] * leg["residual_fraction"], leg["exit_bid_rub"]["combined"])
        * n
        * (ONE - cfg["fee_per_side"])
        for leg, n in pairs
    )
    pnl["combined_illiquid"] = pnl["combined"] - extra_spread
    market = max(ZERO, pnl["base"] - pnl["combined_illiquid"])
    # Present-value cost of one year's delay of all remaining payments
    # for the largest new exposure. A stress test, not a default probability.
    delay = max(groups.values()) * max(ZERO, ONE - ONE / (ONE + benchmark))
    risk = max(market, added, delay)
    joint = state["stress"] + cfg["equity_shock"] * state["equity"] + risk
    if joint > new_managed * policy.maximum_drawdown:
        return None
    scenarios = basket_impacts(
        state["country"],
        pairs,
        fee=cfg["fee_per_side"],
        managed=new_managed,
        remaining=budget - cash_used,
        policy=policy,
    )
    worst = max(scenarios, key=lambda k: scenarios[k]["loss_rub"])
    if scenarios[worst]["limit_state"] == "over_budget":
        return None
    # Each scenario already includes all positions. Never add its losses
    # to the rating stress, the annual exit shock or the delayed cash flows.
    country_loss = max(s["added_loss_rub"] for s in scenarios.values())
    risk = max(risk, country_loss)
    # One group misses every payment, then returns a fraction of face at the
    # horizon. This separate sensitivity never enters ranking or position sizing.
    missed = defaultdict(Decimal)
    for leg, n in pairs:
        missed[leg["group"]] += n * (
            leg["entry_rub"]
            + leg["pnl_rub"]["base"]
            - cfg["recovery_at_horizon"] * leg["face_per_lot_rub"]
        )
    most_exposed = max(missed, key=missed.get)
    return {
        "lots": {leg["isin"]: n for leg, n in pairs},
        "cash_used_rub": cash_used,
        "entry_fees_rub": cash_used - cost,
        "remaining_rub": budget - cash_used,
        "pnl_rub": pnl,
        "base_return_percent": pnl["base"] / budget * HUNDRED,
        "excess_rub": pnl["base"] - budget * benchmark,
        "stressed_excess_rub": pnl["combined_illiquid"] - budget * benchmark,
        "recovery_diagnostic": {
            "group": most_exposed,
            "basket_pnl_rub": pnl["base"] - missed[most_exposed],
        },
        "extra_loss_rub": risk,
        "country_scenarios": scenarios,
        "worst_country_scenario": worst,
        "deterioration_rub": {
            "market_and_liquidity": market,
            "rating_stress": added,
            "one_group_delay": delay,
            "country_repricing": country_loss,
        },
        "after_credit_stress_percent": HUNDRED * credit / new_managed,
        "joint_stress_percent": HUNDRED * joint / new_managed,
        "warning": max(joint, scenarios[worst]["loss_rub"])
        >= new_managed * policy.warning_drawdown,
        "group_share_percent": {
            g: HUNDRED * (state["positions"].get(g, ZERO) + v) / (state["bonds"] + cost)
            for g, v in groups.items()
        },
        "coupon_rub": sum(leg["coupon_rub"] * n for leg, n in pairs),
        "principal_rub": sum(leg["principal_rub"] * n for leg, n in pairs),
    }


def _frontier(legs, budget, state, manager, policy, cfg, benchmark):
    if len(legs) > 10:
        raise ValueError("too_many_books")
    k = min(len(legs), manager["maximum_purchase_count"])
    sampled = _grid(legs, k, cfg["comparison_limit"])
    feasible = checked = 0
    best_by_risk = {}
    for size in range(1, k + 1):
        for items in combinations(legs, size):
            for sizes in product(*(leg["sizes"] for leg in items)):
                checked += 1
                choice = _evaluate(items, sizes, budget, state, manager, policy, cfg, benchmark)
                if choice is None:
                    continue
                feasible += 1
                if choice["excess_rub"] <= 0:
                    continue
                key = choice["extra_loss_rub"]
                if (
                    key not in best_by_risk
                    or choice["excess_rub"] > best_by_risk[key]["excess_rub"]
                ):
                    best_by_risk[key] = choice
    frontier = []
    for _, choice in sorted(best_by_risk.items()):
        if not frontier or choice["excess_rub"] > frontier[-1]["excess_rub"]:
            frontier.append(choice)
    result = {
        "grid_sampled": sampled,
        "combinations": checked,
        "feasible": feasible,
        "frontier_size": len(frontier),
        "variants": {},
    }
    if not frontier:
        result["reason"] = "no_feasible_positive_premium"
        return result
    best = frontier[-1]["excess_rub"]
    chosen = {}
    for style, floor in (
        ("defensive", ZERO),
        ("balanced", cfg["balanced_excess_fraction"]),
        ("higher_return", ONE),
    ):
        point = next(c for c in frontier if c["excess_rub"] >= best * floor)
        signature = tuple(point["lots"].items())
        if signature in chosen:
            result["variants"][style] = {"same_as": chosen[signature]}
            continue
        chosen[signature] = style
        result["variants"][style] = point
    return result


def _candidates(source, context):
    all_issues = [*source["decisions"], *source["new_bond_candidates"]]
    by_isin = {x["isin"]: x for x in all_issues}
    if len(all_issues) != len(by_isin):
        raise ValueError("ambiguous_issuer")
    review = source["opportunity_review"]
    rows = [*review["new_issue_comparisons"], *review["held_issue_comparisons"]]
    if len(set(r["isin"] for r in rows)) != len(rows):
        raise ValueError("ambiguous_quote")
    result = []
    for row in rows:
        meta = by_isin[row["isin"]]
        issuer = _units(meta["emitter_id"])
        key = _group(issuer, context)
        result.append(
            {
                **row,
                "issuer_id": issuer,
                "group": key,
                "band": meta["broad_rating_band"],
                "fraction": meta["stress_loss_fraction"],
                "eligible": (
                    meta.get("bcs_availability_verified") is True
                    if row["origin"] == "NEW"
                    else row["origin"] == "HELD" and meta.get("action") == "ADD_CANDIDATE"
                ),
            }
        )
    return sorted(result, key=lambda r: r["isin"])


def compare_baskets(
    source, quotes, schedules, curve, *, now, capital, context=None, policy_path=DEFAULT_POLICY
):
    """Pure calculation. The existing manager remains authoritative for all limits."""
    context = context or {}
    if now.utcoffset() is None:
        raise ValueError("naive_observation")
    cfg, manager, ratings, policy, country_settings = _settings(policy_path)
    day = now.astimezone(MOSCOW).date()
    report_time = timestamp(source["portfolio_as_of"])
    if (
        report_time.astimezone(MOSCOW).date() != day
        or not -5 <= (now - report_time).total_seconds() <= 7200
    ):
        raise ValueError("stale_portfolio")
    state = _inventory(source, context)
    budget = max(ZERO, min(_amount(capital), state["cash"] - manager["minimum_cash_reserve_rub"]))
    candidates = _candidates(source, context)
    events, country = analyse_country(
        source,
        candidates,
        context,
        country_settings,
        as_of=day,
        managed=state["managed"],
        cash=budget,
        policy=policy,
    )
    state["country"] = country
    risk_only = {
        "version": VERSION,
        "mode": "research_only",
        "orders_created": False,
        "status": "unavailable",
        "as_of": now.isoformat(),
        "country_risk": country,
        "events": events,
        "variants": {},
        "fund_value_rub": state["funds"],
        "budget_rub": budget,
    }
    if curve is None:
        return {**risk_only, "reason": "curve_unavailable"}
    if not 0 <= (day - date.fromisoformat(curve["date"])).days <= 7:
        raise ValueError("curve_time")
    shifts = _scenarios(cfg, events)
    rate = source.get("rate_model") or {}
    key = number(rate.get("current_key_rate_percent"))
    effective = (rate.get("source") or {}).get("effective_date")
    if key is None or not effective or not 0 <= (day - date.fromisoformat(effective)).days <= 7:
        return {**risk_only, "reason": "key_rate_missing_or_stale"}
    benchmark = rate_at(curve, ONE) / 100
    constraints = set(source["opportunity_review"]["global_constraints"])
    if source.get("data_failures"):
        constraints.add("INCOMPLETE_EVIDENCE")
    if any(d.get("action") == "URGENT_REVIEW" for d in source["decisions"]):
        constraints.add("PORTFOLIO_REVIEW")
    if any(d.get("recommended_reduce_units") for d in source["decisions"]):
        constraints.add("REDUCTION_PENDING")
    result = {
        "version": VERSION,
        "mode": "research_only",
        "orders_created": False,
        "as_of": now.isoformat(),
        "status": "conditional" if constraints else "simulation",
        "blockers": sorted(constraints),
        "budget_rub": budget,
        "assumptions": cfg,
        "target_portfolio_percent": policy.target_annual_return * HUNDRED,
        "portfolio_return_forecast": None,
        "limitations": [
            "Incremental one-year scenarios only. No pathwise drawdown or default probabilities.",
            "Idle cash earns zero. The OFZ proxy uses the entire budget before trading costs.",
            "ACT/365 from observation date. Settlement lag, holidays and taxes not modelled.",
            "Verify issuer funding, group links and material events before any recommendation.",
        ],
        "macro": {
            "key_rate_percent": key,
            "source": rate["source"],
            "ofz_curve": curve,
            "target_above_one_year_ofz_pp": (policy.target_annual_return - benchmark) * HUNDRED,
            "slope_3y_minus_1y_pp": rate_at(curve, Decimal(3)) - benchmark * 100,
            "yield_shifts_pp": shifts,
        },
        "baseline": {
            "cash_pnl_rub": ZERO,
            "fund_value_rub": state["funds"],
            "one_year_ofz_proxy_rub": budget * benchmark,
            "credit_stress_rub": state["stress"],
            "credit_plus_equity_shock_rub": state["stress"] + state["equity"] * cfg["equity_shock"],
        },
        "events": events,
        "country_risk": country,
        "excluded": {},
        "priced": [],
        "variants": {},
        "group_mapping_missing": sorted(
            {c["issuer_id"] for c in candidates if c["group"].startswith("issuer:")}
            | {
                x["emitter_id"]
                for x in source["decisions"]
                if _group(x["emitter_id"], context).startswith("issuer:")
            }
        ),
    }
    if result["group_mapping_missing"]:
        result["status"] = "conditional"
        result["blockers"].append("GROUP_MAPPING_INCOMPLETE")
    for incomplete, reason in (
        (country["profile_gaps"], "EXPOSURES_INCOMPLETE"),
        (country["funding"]["uncovered_issuers"], "FUNDING_CHECK_REQUIRED"),
        (country["unpriced"], "UNPRICED_COUNTRY_RISK"),
        (country["funding"]["review_issuers"], "FUNDING_GAP_REVIEW"),
    ):
        if incomplete:
            result["status"] = "conditional"
            result["blockers"].append(reason)
    over_budget = country["worst_loss_percent"] > policy.maximum_drawdown * HUNDRED
    if over_budget:
        result["blockers"].append("COUNTRY_RISK_LIMIT")
    if country["unpriced"]:
        result.update(status="unavailable", reason="unpriced_country_risk")
        return result
    if over_budget:
        result["status"] = "no_selection"
        result["reason"] = "current_portfolio_over_scenario_budget"
        return result
    if not any(e["scope"] == "macro" and e["status"] == "verified" for e in events["evidence"]):
        result["status"] = "conditional"
        result["blockers"].append("MACRO_BRIEF_MISSING")
    if budget <= 0 or constraints - {"PORTFOLIO_REVIEW", "REDUCTION_PENDING"}:
        result.update(status="unavailable", reason="no_cash_or_incomplete_data")
        return result
    legs = []
    forbidden = {
        _group(d["emitter_id"], context)
        for d in source["decisions"]
        if d.get("credit_warning")
        or d.get("action") in ("URGENT_REVIEW", "REDUCE_RISK")
        or (d.get("contextual_review") or {}).get("mode", "NORMAL") != "NORMAL"
    }
    forbidden.update(_group(i, context) for i in country["funding"]["review_issuers"])
    for row in candidates:
        i = row["isin"]
        if i in events["excluded"] or i in events["pending"]:
            result["excluded"][i] = (
                "adverse_event" if i in events["excluded"] else "needs_verification"
            )
        elif row["group"] in forbidden:
            result["excluded"][i] = "issuer_or_group_review"
        elif (
            not row["eligible"]
            or not row.get("standalone_capacity")
            or set(row["constraints"]) != constraints
            or row["standalone_capacity"].get("conditional_on_review") is not bool(constraints)
            or row["band"] not in {"HIGHEST", "HIGH", "STRONG", "ADEQUATE"}
        ):
            result["excluded"][i] = "eligibility_or_capacity"
        elif i not in schedules or i not in quotes:
            result["excluded"][i] = "missing_schedule_or_quote"
        else:
            try:
                leg = _price(
                    row,
                    quotes[i],
                    schedules[i],
                    now=now,
                    max_age=cfg["max_age_seconds"],
                    capital=budget,
                    curve=curve,
                    shifts=shifts,
                    cfg=cfg,
                    ratings=ratings,
                    manager=manager,
                )
                leg["residual_fraction"] = ONE - leg["principal_rub"] / (
                    _amount(quotes[i]["face_rub"], positive=True) * leg["lot_units"]
                )
                leg["country"] = price_country_leg(
                    leg, quotes[i], country_settings, country, events
                )
                legs.append(leg)
            except (ArithmeticError, KeyError, TypeError, ValueError) as exc:
                reason = str(exc)
                result["excluded"][i] = (
                    reason if reason.isidentifier() and len(reason) < 48 else "bad_inputs"
                )
    result.update(_frontier(legs, budget, state, manager, policy, cfg, benchmark))
    for leg in legs:
        leg.pop("sizes", None)
        leg.pop("residual_fraction", None)
        result["priced"].append(leg)
    if not result["variants"]:
        result["status"] = "no_selection"
    return result


def collect_research(source, quotes, capital, root, *, terms):
    """Bounded public reads for the paper report only. Never fetch brokerage data."""
    from concurrent.futures import ThreadPoolExecutor
    from dataclasses import asdict

    from .curve import fetch_curve
    from .local_state import load_state
    from .market.moex import MoexIssClient

    context = load_state(root.parent / "state" / "research-context.json")
    day = timestamp(source["portfolio_as_of"]).astimezone(MOSCOW).date()
    selected = [i for i, q in quotes.items() if q.get("status") == "ok"]
    if len(selected) > 10:
        raise ValueError("too_many_books")

    def schedule(isin):
        try:
            facts = terms[isin]
            if (
                facts.get("benchmark")
                or not facts.get("coupon")
                or not facts.get("maturity")
                or (facts.get("offer") and facts["offer"] >= day)
                or facts["face"] != number(quotes[isin]["face_rub"])
            ):
                return None
            s = MoexIssClient(max_attempts=1).fetch_bond_schedule(isin)
            payments = [x.coupon_date for x in s.coupons if x.coupon_date > day]
            principal = [x.amortization_date for x in s.amortizations if x.amortization_date > day]
            if (
                s.isin == isin
                and min(payments) == facts["coupon"]
                and max(principal) == facts["maturity"]
            ):
                return json.loads(json.dumps(asdict(s), default=str))
        except (OSError, ValueError, RuntimeError, ArithmeticError, KeyError, TypeError):
            pass
        return None

    with ThreadPoolExecutor(max_workers=4) as pool:
        future = pool.submit(fetch_curve, as_of=day)
        calendars = {
            i: sch for i, sch in zip(selected, pool.map(schedule, selected), strict=True) if sch
        }
        try:
            curve = future.result()
        except (ValueError, OSError):
            curve = None
    result = compare_baskets(
        source, quotes, calendars, curve, now=datetime.now(UTC), capital=capital, context=context
    )
    return json.loads(json.dumps(result, default=str))
