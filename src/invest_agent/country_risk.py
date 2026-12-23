"""Coherent revaluation shocks for an existing RUB portfolio and incremental lots.

Sensitivities, not a forecast of the conflict, a probability model, a cash-flow
default loss or an order. Each scenario is summed before comparing scenarios.
"""

from collections import defaultdict
from datetime import date
from decimal import Decimal

from .funding_stress import funding_report
from .history import number
from .market_events import RISK_CHANNELS, _label, _valid_link, events_for

D = Decimal
ZERO, ONE, PCT = D(0), D(1), D(100)
REQUIRED = {"prolonged_war", "escalation", "settlement_freeze", "recession"}


def validate(settings):
    cases = settings["scenarios"]
    if not REQUIRED.issubset(cases) or settings["liquid_days"] != [1, 5, 20]:
        raise ValueError("incomplete_country_scenarios")
    if any(not ZERO <= x <= 10 for x in settings["credit_multipliers"].values()):
        raise ValueError("invalid_credit_multiplier")
    for case in cases.values():
        if not (
            case["channels"]
            and set(case["channels"]) <= RISK_CHANNELS
            and all(-50 <= case[k] <= 50 for k in ("rates_short_pp", "rates_long_pp"))
            and all(0 <= case[k] <= 50 for k in ("credit_pp", "exposed_extra_pp"))
            and all(
                0 <= case[k] <= 1
                for k in (
                    "equity_loss",
                    "exposed_equity_extra",
                    "bid_depth_left",
                    "refinancing_cut",
                )
            )
            and case["equity_loss"] + case["exposed_equity_extra"] <= ONE
            and -1 < case["fx_depreciation"] <= 5
            and all(
                type(case[k]) is int and case[k] >= 0
                for k in ("settlement_delay_sessions", "collection_delay_days")
            )
        ):
            raise ValueError("invalid_country_scenario")
    return settings


def _profiles(context, day):
    verified, missing = {}, []
    for key, row in context.get("risk_profiles", {}).items():
        try:
            checked = date.fromisoformat(row["checked_on"])
            until = date.fromisoformat(row["valid_until"])
            if not (
                checked <= day <= until
                and (until - checked).days <= 90
                and row["status"] == "verified"
                and _valid_link(row["source_url"])
                and _label(row["sector"], 80)
                and isinstance(row["channels"], list)
                and set(row["channels"]) <= RISK_CHANNELS
            ):
                raise ValueError
            verified[key] = {
                k: row[k] for k in ("sector", "channels", "checked_on", "valid_until", "source_url")
            }
        except (ValueError, TypeError, KeyError):
            missing.append(key)
    return verified, missing


def _key(issuer, context):
    group = context.get("groups", {}).get(str(issuer))
    return "group:" + group.strip().casefold() if group else "issuer:" + str(issuer)


def fund_marks(source):
    """Broker marks count toward managed NAV, never toward spendable cash."""
    marks = defaultdict(Decimal)
    for row in (source.get("asset_dynamics") or {}).get("assets", []):
        if row.get("instrument_type") != "FUND" or not row.get("tradable", True):
            continue
        amount = number(row.get("market_value_rub"))
        if amount is None or amount < ZERO or not _label(row.get("ticker"), 80):
            raise ValueError("invalid_fund_mark")
        if amount == ZERO and number(row.get("quantity")) == ZERO:
            continue
        marks["fund:" + row["ticker"]] += amount
    return dict(marks)


def _members(source, candidates, context, profiles, funds):
    """Include all holdings in the news matching set, even non-candidates."""
    members = {
        r["isin"]: dict(isin=r["isin"], issuer_id=r["emitter_id"]) for r in source["decisions"]
    }
    for c in candidates:
        members[c["isin"]] = dict(isin=c["isin"], issuer_id=c["issuer_id"])
    for row in members.values():
        key = str(row["issuer_id"])
        row.update(
            group=context.get("groups", {}).get(key), sector=profiles.get(key, {}).get("sector")
        )
    for stock in (source.get("asset_dynamics") or {}).get("assets", []):
        if stock.get("instrument_type") != "STOCK" or not stock.get("tradable", True):
            continue
        ticker = stock["ticker"]
        issuer = context.get("equity_issuers", {}).get(ticker)
        key = "equity:" + ticker
        profile = profiles.get(key, profiles.get(str(issuer), {}))
        members[key] = dict(
            isin=key,
            issuer_id=issuer,
            sector=profile.get("sector"),
            group=context.get("groups", {}).get(str(issuer)),
        )
    for key in funds:
        members[key] = dict(isin=key, issuer_id=None, sector=profiles.get(key, {}).get("sector"))
    return list(members.values())


def _shock(case, channels, confirmed):
    # A shock is present even in a quiet news cycle. A known exposure or
    # matched adverse event adds *one* sensitivity, never one per headline.
    return sorted(set(case["channels"]) & (set(channels) | set(confirmed)))


def _bond_fall(row, case, multipliers, exposed, floating=False):
    """Duration approximation for an immediate move, not one-year income."""
    duration = number(row.get("duration_days"))
    band = row["broad_rating_band"]
    if duration is None or duration <= 0 or band not in multipliers:
        return None
    years = duration / 365
    weight = max(ZERO, min(ONE, (years - ONE) / 2))
    rates = case["rates_short_pp"] * (ONE - weight) + case["rates_long_pp"] * weight
    spread = case["credit_pp"] * multipliers[band]
    if exposed:
        spread += case["exposed_extra_pp"]
    y = number(row.get("comparable_yield_percent"))
    proxy = floating or y is None or y <= 0
    # Unknown reset lag: use the full duration for adverse moves. Do not
    # credit lower rates or treat an unverified floater YTM as a fixed yield.
    if proxy:
        rates = max(ZERO, rates)
    # No assumed price uplift can hedge another name's loss in this screen.
    shock = max(ZERO, rates + spread)
    loss = min(ONE, years * shock / (PCT if proxy else PCT + y))
    return {"loss_fraction": loss, "curve_pp": rates, "spread_pp": spread, "duration_proxy": proxy}


def _severity(fraction, policy):
    if fraction > policy.maximum_drawdown:
        return "over_budget"
    return "review" if fraction >= policy.warning_drawdown else "within_scenario_budget"


def analyse_country(source, candidates, context, settings, *, as_of, managed, cash, policy):
    cases = validate(settings)["scenarios"]
    profiles, invalid = _profiles(context, as_of)
    funds = fund_marks(source)
    members = _members(source, candidates, context, profiles, funds)
    events = events_for(source, members, as_of=as_of, observations=context.get("observations", []))
    funding = funding_report(context.get("funding_profiles", []), as_of=as_of, scenarios=cases)
    issuers = {r["issuer_id"] for r in members if r["issuer_id"] is not None}
    funding["uncovered_issuers"] = sorted(issuers - set(funding["covered_issuers"]))
    unknown = {str(k) for k in issuers if str(k) not in profiles}
    floats = {
        r["isin"]
        for r in (source.get("rate_model") or {}).get("bonds", [])
        if "FLOATER" in r.get("model_type", "")
    }
    assets = (source.get("asset_dynamics") or {}).get("assets", [])
    stocks = [a for a in assets if a.get("instrument_type") == "STOCK" and a.get("tradable", True)]
    stock_total = sum((number(row["market_value_rub"]) for row in stocks), ZERO)
    # A verified sector or a market quote alone does not price a fund's stress.
    # Keep modelling the other holdings and report their losses as lower bounds.
    missing, proxies = set(funds), set()
    result = {}
    for code, case in cases.items():
        by_group = defaultdict(Decimal)
        bond_loss = equity_loss = ZERO
        drivers = []
        for row in source["decisions"]:
            isin, issuer = row["isin"], row["emitter_id"]
            group = _key(issuer, context)
            profile = profiles.get(str(issuer), {})
            hits = _shock(
                case, profile.get("channels", []), events["candidate_channels"].get(isin, [])
            )
            impact = _bond_fall(row, case, settings["credit_multipliers"], hits, isin in floats)
            if impact is None:
                missing.add(isin)
                continue
            if impact["duration_proxy"]:
                proxies.add(isin)
            loss = number(row["market_value_rub"]) * impact["loss_fraction"]
            bond_loss += loss
            by_group[group] += loss
            drivers.append(
                {"asset": isin, "group": group, "channels": hits, "loss_rub": loss, **impact}
            )
        for row in stocks:
            ticker = row["ticker"]
            key = "equity:" + ticker
            issuer = context.get("equity_issuers", {}).get(ticker)
            if issuer is not None and (type(issuer) is not int or issuer <= 0):
                raise ValueError("invalid_equity_issuer")
            group = key if issuer is None else _key(issuer, context)
            profile = profiles.get(key, profiles.get(str(issuer), {}))
            if not profile:
                unknown.add(key)
            hits = _shock(
                case, profile.get("channels", []), events["candidate_channels"].get(key, [])
            )
            fraction = case["equity_loss"] + (case["exposed_equity_extra"] if hits else ZERO)
            loss = number(row["market_value_rub"]) * fraction
            equity_loss += loss
            by_group[group] += loss
            drivers.append(
                {
                    "asset": ticker,
                    "group": group,
                    "loss_fraction": fraction,
                    "channels": hits,
                    "loss_rub": loss,
                }
            )
        total = bond_loss + equity_loss
        result[code] = {
            "label": case["label"],
            "loss_rub": total,
            "loss_percent": PCT * total / managed,
            "equity_loss_rub": equity_loss,
            "bond_loss_rub": bond_loss,
            "fund_loss_rub": None if funds else ZERO,
            "limit_state": "incomplete" if missing else _severity(total / managed, policy),
            "lower_bound_only": bool(missing),
            "headroom_rub": None if missing else policy.maximum_drawdown * managed - total,
            # Reverse test at the same bond marks, not a forecast of equity returns.
            "equity_fall_at_limit_percent": (
                None
                if missing or stock_total == 0
                else PCT * (policy.maximum_drawdown * managed - bond_loss) / stock_total
            ),
            "active_macro_channels": sorted(set(case["channels"]) & set(events["active_channels"])),
            "largest_drivers": sorted(drivers, key=lambda x: -x["loss_rub"])[:5],
            "group_losses_rub": dict(sorted(by_group.items(), key=lambda x: -x[1])),
            "settlement_delay_sessions": case["settlement_delay_sessions"],
            "bid_depth_left": case["bid_depth_left"],
        }
    worst = max(result, key=lambda k: result[k]["loss_rub"])
    high = result[worst]
    return events, {
        "mode": "research_only",
        "scenarios": result,
        "assumptions": cases,
        "worst_scenario": worst,
        "worst_loss_percent": high["loss_percent"],
        "limit_state": high["limit_state"] if not missing else "incomplete",
        "unpriced": sorted(missing),
        "unpriced_funds_rub": funds,
        "lower_bound_only": bool(missing),
        "duration_proxies": sorted(proxies),
        "profile_gaps": sorted(unknown),
        "invalid_profile_keys": sorted(invalid),
        "profiles": profiles,
        "credit_multipliers": settings["credit_multipliers"],
        "funding": funding,
        "cash_without_sales_rub": cash,
        "shock_scope": "instant_repricing_not_drawdown_or_probability",
        "non_cash_marks_are_not_withdrawable": True,
    }


def price_country_leg(leg, quote, settings, country, events):
    """Stress a new lot at the observed bid. Fees and spread enter exactly once."""
    profile = country["profiles"].get(str(leg["issuer_id"]), {})
    confirmed = events["candidate_channels"].get(leg["isin"], [])
    row = dict(
        duration_days=leg["duration_days"],
        broad_rating_band=leg["band"],
        comparable_yield_percent=leg["yield_percent"],
    )
    impacts = {}
    for code, case in settings["scenarios"].items():
        hits = _shock(case, profile.get("channels", []), confirmed)
        effect = _bond_fall(row, case, settings["credit_multipliers"], hits)
        if effect is None:
            raise ValueError("country_risk_unknown")
        bid = leg["bid_lot_rub"] * (ONE - effect["loss_fraction"])
        impacts[code] = {
            **effect,
            "channels": hits,
            "stressed_bid_rub": bid,
            "mark_loss_rub": leg["lot_rub"] - bid,
            "bid_lots": int(quote["bid_lots"] * case["bid_depth_left"]),
        }
    return impacts


def basket_impacts(country, pairs, *, fee, managed, remaining, policy):
    """Apply each coherent shock once to incumbent assets and added lots."""
    impacts = {}
    for code, base in country["scenarios"].items():
        extra = ZERO
        sellable = ZERO
        for leg, count in pairs:
            mark = leg["country"][code]
            extra += mark["mark_loss_rub"] * count
            sellable += min(count, mark["bid_lots"]) * mark["stressed_bid_rub"] * (ONE - fee)
        loss = base["loss_rub"] + extra
        ratio = loss / managed
        delay = base["settlement_delay_sessions"]
        impacts[code] = {
            "loss_rub": loss,
            "loss_percent": ratio * PCT,
            "added_loss_rub": extra,
            "limit_state": _severity(ratio, policy),
            "cash_if_exiting_new_lots_rub": {
                str(t): remaining + (sellable if t >= 1 + delay else ZERO) for t in (1, 5, 20)
            },
        }
    return impacts
