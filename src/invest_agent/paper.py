"""One non-overlapping virtual experiment, separate from allocation and execution."""

from __future__ import annotations

import json
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal
from pathlib import Path

from .bond_report import market_yield
from .decision_journal import read_prior
from .history import MOSCOW, number, timestamp

VERSION = "dirty-bid-7d-v1"
DAYS = 7
FEE = Decimal("0.001")  # modelling assumption on each leg, not a broker tariff
ZERO = Decimal(0)
ONE = Decimal(1)
HUNDRED = Decimal(100)


def _positive(value):
    result = number(value)
    if result is None or result <= 0:
        raise ValueError("Missing or invalid positive input")
    return result


def _integer(value):
    parsed = _positive(value)
    if parsed != int(parsed):
        raise ValueError("Partial lot")
    return int(parsed)


def _quote_ok(quote, now, max_age):
    if quote.get("status") != "ok":
        return False
    for name in ("received_at", "quote_received_at", "observed_at"):
        moment = timestamp(quote[name])
        if moment.astimezone(MOSCOW).date() != now.astimezone(MOSCOW).date():
            return False
        age = (now - moment).total_seconds()
        if age < -5 or (name != "observed_at" and age > max_age):
            return False
    return True


def terms_for(moex):
    facts = moex.facts
    return {
        "maturity": facts.maturity_date,
        "benchmark": facts.coupon_benchmark,
        "offer": facts.offer_date,
        "coupon": facts.next_coupon_date,
        "face": facts.face_value,
        "yield_basis": market_yield(moex)[1],
        "security_source": facts.source_url,
    }


def _leg(row, quote, terms, capital, day, now, max_age):
    capacity = row["standalone_capacity"]
    if not _quote_ok(quote, now, max_age) or row.get("settlement") != "T1":
        raise ValueError("book")
    due = day + timedelta(days=DAYS)
    # This first experiment only spans periods without a contractual payment.
    # No made-up coupon amounts, reinvestment, early call or rollover.
    if (
        not terms.get("coupon")
        or not terms.get("maturity")
        or min(terms["coupon"], terms["maturity"]) <= due
        or (terms.get("offer") and terms["offer"] <= due)
    ):
        raise ValueError("payment_window")
    if _positive(quote["face_rub"]) != _positive(terms["face"]):
        raise ValueError("nominal")
    cost = _positive(quote["ask_lot_rub"])
    bid = _positive(quote["bid_lot_rub"])
    units = _integer(quote["lot_units"])
    if (
        bid > cost
        or cost != _positive(row["dirty_lot_rub"])
        or units != _integer(row["units"])
        or cost - bid != number(row["round_trip_spread_rub"])
    ):
        raise ValueError("mixed_prices")
    size = min(
        _integer(capacity["max_units"]) // units,
        _integer(quote["max_buy_lots"]),
        _integer(quote["ask_lots"]),
        _integer(quote["bid_lots"]),
        int(capital // (cost * (ONE + FEE))),
    )
    if size < 1:
        raise ValueError("capacity")
    annual = _positive(row["market_yield_percent"])
    if annual > 100 or not terms["yield_basis"].startswith(("к погашению", "к оферте")):
        raise ValueError("yield_basis")
    stress = _positive(row["added_credit_stress_rub"]) / cost
    if stress > ONE:
        raise ValueError("stress")
    spent = cost * size * (ONE + FEE)
    spare = capital - spent
    # Sensitivity only. The realised paper mark uses the later bid, never this proxy.
    growth = (ONE + annual / HUNDRED) ** (Decimal(DAYS) / 365)
    model_bid = bid + cost * (growth - ONE)
    estimate = spare + model_bid * size * (ONE - FEE) - capital
    return {
        "isin": row["isin"],
        "lots": size,
        "units": units * size,
        "entry": quote,
        "uninvested_rub": spare,
        "entry_debit_rub": spent,
        "stress_fraction": stress,
        "stress_rub": stress * cost * size,
        "duration_days": _positive(row["duration_days"]),
        "yield_basis": terms["yield_basis"],
        "market_yield_percent": annual,
        "next_coupon": terms["coupon"].isoformat(),
        "maturity": terms["maturity"].isoformat(),
        "offer": terms["offer"].isoformat() if terms.get("offer") else None,
        "security_source": terms["security_source"],
        "scenario_pnl_rub": estimate,
        "break_even_bid_per_lot_rub": spent / (size * (ONE - FEE)),
    }


def compare(review, quotes, terms, cash, now, max_age):
    day = now.astimezone(MOSCOW).date()
    result = {"status": "unavailable", "skipped": {}, "comparison": None}
    capital = number(cash)
    if capital is None or capital <= 0:
        return {**result, "reason": "no_settled_cash"}
    legs = []
    rows = [*review["new_issue_comparisons"], *review["held_issue_comparisons"]]
    constraints = set(review["global_constraints"])
    if constraints - {"PORTFOLIO_REVIEW", "REDUCTION_PENDING"}:
        return {**result, "reason": "incomplete_evidence"}
    for row in rows:
        isin = row["isin"]
        capacity = row.get("standalone_capacity")
        if (
            not capacity
            or set(row["constraints"]) != constraints
            or capacity.get("conditional_on_review") is not bool(constraints)
        ):
            result["skipped"][isin] = "limits_or_missing_evidence"
            continue
        try:
            legs.append(_leg(row, quotes[isin], terms[isin], capital, day, now, max_age))
        except (KeyError, ValueError, ArithmeticError, TypeError) as exc:
            reasons = {
                "payment_window",
                "mixed_prices",
                "nominal",
                "book",
                "capacity",
                "yield_basis",
                "stress",
            }
            result["skipped"][isin] = str(exc) if str(exc) in reasons else "missing_inputs"
    if not legs:
        return {**result, "reason": "no_eligible_lot"}
    leader = min(legs, key=lambda x: (-x["market_yield_percent"], x["isin"]))
    safer = [
        leg
        for leg in legs
        if leg["stress_fraction"] < leader["stress_fraction"]
        and leg["stress_rub"] < leader["stress_rub"]
        and abs(leg["duration_days"] - leader["duration_days"]) <= leader["duration_days"] / 5
    ]
    alternative = min(safer, key=lambda x: (-x["scenario_pnl_rub"], x["isin"]), default=None)
    comparison = {
        "capital_rub": capital,
        "cash_pnl_rub": ZERO,
        "yield_leader": leader,
        "lower_stress": alternative,
        "extra_loss_to_erase_advantage_rub": None,
        "premium_vs_lower_stress_rub": None,
        "extra_stress_rub": None,
        "alternative_gap": None if alternative else "no_lower_stress_within_20pct_duration",
    }
    if alternative:
        premium = leader["scenario_pnl_rub"] - alternative["scenario_pnl_rub"]
        comparison.update(
            premium_vs_lower_stress_rub=premium,
            extra_loss_to_erase_advantage_rub=max(ZERO, premium),
            extra_stress_rub=leader["stress_rub"] - alternative["stress_rub"],
        )
    # A conditional comparison is evidence for investigation only. It never opens a trial.
    return {
        **result,
        "status": "conditional" if constraints else "eligible",
        "comparison": comparison,
    }


def _positions(trial):
    return [trial[k] for k in ("yield_leader", "lower_stress") if trial.get(k)]


def _mark(trial, quotes, now, max_age):
    today = now.astimezone(MOSCOW).date()
    due = date.fromisoformat(trial["due"])
    marks = {}
    if today > due:
        return {"status": "unknown", "reason": "missed_horizon"}
    for leg in _positions(trial):
        q = quotes.get(leg["isin"], {})
        entry = leg["entry"]
        try:
            if (
                not _quote_ok(q, now, max_age)
                or q["board"] != entry["board"]
                or _integer(q["lot_units"]) != _integer(entry["lot_units"])
                or _integer(q["bid_lots"]) < leg["lots"]
                or _positive(q["face_rub"]) != _positive(entry["face_rub"])
                or number(q["accrued_rub"]) < number(entry["accrued_rub"])
                or date.fromisoformat(leg["next_coupon"]) <= today
            ):
                raise ValueError("Cannot verify cash flows or exit")
            proceeds = leg["lots"] * _positive(q["bid_lot_rub"]) * (ONE - FEE)
            marks[leg["isin"]] = {
                "pnl_rub": proceeds - _positive(leg["entry_debit_rub"]),
                "exit": q,
            }
        except (KeyError, ValueError, TypeError, ArithmeticError):
            return {"status": "unknown", "reason": "unverified_exit_or_cash_flow"}
    leader = marks[trial["yield_leader"]["isin"]]["pnl_rub"]
    lower = trial.get("lower_stress")
    return {
        "status": "complete" if today == due else "interim",
        "marks": marks,
        "cash_pnl_rub": ZERO,
        "vs_cash_rub": leader,
        "vs_lower_stress_rub": leader - marks[lower["isin"]]["pnl_rub"] if lower else None,
    }


def advance(previous, candidate, quotes, now, max_age):
    day = now.astimezone(MOSCOW).date()
    trial = previous.get("trial") if previous else None
    outcome = None
    if trial:
        if previous["paper_version"] != VERSION:
            return None, {"status": "unknown", "reason": "version_changed"}
        mark = _mark(trial, quotes, now, max_age)
        if day < date.fromisoformat(trial["due"]):
            trial = {**trial, "marks": {**trial["marks"], day.isoformat(): mark}}
            return trial, None
        outcome = {
            **mark,
            "opened": trial["opened"],
            "due": trial["due"],
            "entry_id": trial["entry_id"],
        }
        if mark["status"] == "complete":
            marks = [*trial["marks"].values(), mark]
            outcome["observations"] = sum(m["status"] != "unknown" for m in marks)
            outcome["unavailable_marks"] = DAYS - outcome["observations"]
            capital = _positive(trial["capital_rub"])
            for isin, row in mark["marks"].items():
                peak, drawdown = capital, ZERO
                for m in marks:
                    if m["status"] == "unknown":
                        continue
                    equity = capital + number(m["marks"][isin]["pnl_rub"])
                    peak = max(peak, equity)
                    drawdown = max(drawdown, (peak - equity) / peak)
                row["observed_drawdown_fraction"] = drawdown
                row["return_fraction"] = row["pnl_rub"] / capital
        trial = None
    if candidate["status"] == "eligible":
        trial = {
            **candidate["comparison"],
            "opened": day.isoformat(),
            "due": (day + timedelta(days=DAYS)).isoformat(),
            "entry_id": now.isoformat(),
            "marks": {},
        }
    return trial, outcome


def daily_paper(source, report, bonds, checks, client, access_token, cash, root: Path, max_age):
    """Only on a daily read. Never modify recommendations, limits or real holdings."""
    from .paper_quotes import enrich_quotes, exit_quotes

    observed = timestamp(source["portfolio_as_of"])
    due, last = read_prior(root, source, observed)
    review = source["opportunity_review"]
    terms = {x.moex.facts.isin: terms_for(x.moex) for x in bonds.positions}
    terms.update(
        {
            x.isin: terms_for(x.observation)
            for x in report.new_bond_candidates
            if x.observation is not None
        }
    )
    quotes = enrich_quotes(
        review, checks, bonds, client, access_token, now=datetime.now(UTC), max_age=max_age
    )
    marks = dict(quotes)
    if last and last.get("trial"):
        missing = [
            leg["isin"]
            for leg in _positions(last["trial"])
            if quotes.get(leg["isin"], {}).get("status") != "ok"
        ]
        if missing:
            marks.update(
                exit_quotes(missing, client, access_token, now=datetime.now(UTC), max_age=max_age)
            )
    now = datetime.now(UTC)
    if source.get("data_failures"):
        comparison = {"status": "unavailable", "reason": "incomplete_evidence", "comparison": None}
    else:
        comparison = compare(review, quotes, terms, cash, now, max_age)
    baskets = None
    if "portfolio" in source:
        from .basket_research import collect_research

        try:
            baskets = collect_research(source, quotes, cash, root, terms=terms)
        except (
            ValueError,
            KeyError,
            TypeError,
            ArithmeticError,
            AttributeError,
            OSError,
            RuntimeError,
        ) as error:
            baskets = {
                "status": "unavailable",
                "mode": "research_only",
                "reason": type(error).__name__,
                "orders_created": False,
            }
        country = baskets.get("country_risk", {})
        events = baskets.get("events", {})
        trial_isins = {leg["isin"] for leg in _positions(comparison.get("comparison") or {})}
        blocked = set(events.get("pending", {})) | set(events.get("excluded", {}))
        if comparison["status"] == "eligible" and (
            country.get("limit_state") not in {"within_scenario_budget", "review"}
            or bool(trial_isins & blocked)
            or country.get("funding", {}).get("review_issuers")
        ):
            comparison.update(status="conditional", reason="country_or_issuer_review")
    # Continue marking old observations even when new virtual entries are paused.
    trial, outcome = advance(last, comparison, marks, now, max_age)
    result = {
        "version": VERSION,
        "mode": "research_only",
        "due": due,
        "as_of": now.isoformat(),
        "screen": comparison,
        "trial": trial,
        "outcome": outcome,
        "assumptions": {
            "horizon_calendar_days": DAYS,
            "fee_fraction_each_side": FEE,
            "tax": "excluded",
            "cash_interest": ZERO,
            "cash_flows": "no_payment_window_only",
            "scenario": "MOEX annual indication compounded over 7 days, unchanged spread. "
            "Not a forecast. Paper exit uses the actual later dirty bid and depth.",
            "scope": "Two independent alternatives vs idle cash, never a funded basket. "
            "Leader by yield is a benchmark, not the live manager allocation.",
        },
    }
    if baskets is not None:
        result["baskets"] = baskets
    return json.loads(json.dumps(result, default=str))
