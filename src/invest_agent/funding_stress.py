"""Offline issuer liquidity sensitivities, separate from portfolio losses.

All horizons are cumulative from the opening cash date, not successive buckets.
Collections and operating expenses exclude financing. Principal and interest are
due on existing debt. New funding is incremental usable cash, net of its own
service through each horizon. Only the upper bound includes uncommitted funding.
FX exposures after hedges are already in the base amounts. Only RUB floating
debt with interest payable by the horizon contributes
to the rate sensitivity. No probabilities or assumed daily collection pattern.
"""

from collections import Counter
from datetime import date, timedelta
from decimal import Decimal
from urllib.parse import urlsplit

from .history import number
from .market_events import _day, _positive_id, _valid_link

DAYS = (30, 90, 365)
PROFILE = {
    "issuer_id",
    "source_url",
    "as_of",
    "checked_on",
    "valid_until",
    "status",
    "cash_rub",
    "horizons",
}
FIELDS = {
    "collections_rub",
    "operating_outflows_rub",
    "principal_due_rub",
    "base_interest_rub",
    "floating_rub_days",
    "net_fx_payments_rub",
    "fx_collections_rub",
    "committed_rub",
    "uncommitted_rub",
}
ZERO = Decimal(0)


def _amount(value, *, signed=False):
    x = number(value)
    if x is None or (x < 0 and not signed):
        raise ValueError("invalid funding amount")
    return x


def _profile(record, today):
    if set(record) != PROFILE or record["status"] != "verified":
        raise ValueError("unverified or incomplete profile")
    url = record["source_url"]
    if not _valid_link(url) or ("." + urlsplit(url).hostname.rstrip(".")).endswith(
        (".t.me", ".telegram.me")
    ):
        raise ValueError("invalid funding evidence")
    start, checked, valid = (_day(record[k]) for k in ("as_of", "checked_on", "valid_until"))
    if not (
        start <= checked <= today <= valid
        and (valid - checked).days <= 30
        and (today - start).days < DAYS[0]
    ):
        raise ValueError("stale or future funding profile")
    cash = _amount(record["cash_rub"])
    data = record["horizons"]
    if not isinstance(data, dict) or set(data) != {str(d) for d in DAYS}:
        raise ValueError("incomplete funding horizons")
    rows = {0: dict.fromkeys(FIELDS, ZERO)}
    previous = {}
    for day in DAYS:
        raw = data[str(day)]
        if not isinstance(raw, dict) or set(raw) != FIELDS:
            raise ValueError("incomplete funding amounts")
        row = {k: _amount(raw[k], signed=k == "net_fx_payments_rub") for k in FIELDS}
        row["expenses"] = (
            row["operating_outflows_rub"] + row["principal_due_rub"] + row["base_interest_rub"]
        )
        row["fx_out"] = row["net_fx_payments_rub"] + row["fx_collections_rub"]
        row["other_out"] = row["expenses"] - row["fx_out"]
        row["other_in"] = row["collections_rub"] - row["fx_collections_rub"]
        if any(v < previous.get(k, ZERO) for k, v in row.items() if k != "net_fx_payments_rub"):
            raise ValueError("inconsistent cumulative funding amounts")
        rows[day] = previous = row
    return start, cash, rows


def _scenario(start, cash, rows, shock):
    rate = _amount(shock["rates_short_pp"], signed=True)
    fx = _amount(shock["fx_depreciation"], signed=True)
    cut = _amount(shock["refinancing_cut"])
    delay = shock["collection_delay_days"]
    if fx <= -1 or cut > 1 or type(delay) is not int or delay < 0:
        raise ValueError("invalid funding shock")
    result, previous_interest = {}, ZERO
    for day in DAYS:
        row = rows[day]
        extra_interest = row["floating_rub_days"] * rate / 36500
        interest = row["base_interest_rub"] + extra_interest
        if interest < previous_interest:
            raise ValueError("unknown interest floor")
        previous_interest = interest
        # A collection shifted past the horizon brings neither cash nor FX upside.
        cutoff = max(0, day - delay)
        early = rows[max(t for t in rows if t <= cutoff)]
        late = rows[min(t for t in rows if t >= cutoff)]
        before_receipts = (
            cash + row["committed_rub"] - row["expenses"] - extra_interest - fx * row["fx_out"]
        )
        uncertain = row["uncommitted_rub"] * (1 - cut)
        low, high_without = (
            before_receipts + r["collections_rub"] + fx * r["fx_collections_rub"]
            for r in (early, late)
        )
        high = high_without + uncertain
        result[str(day)] = {
            "date": (start + timedelta(days=day)).isoformat(),
            "status": "gap" if high < 0 else "possible_gap" if low < 0 else "covered",
            "min_balance_rub": low,
            "max_balance_rub": high,
            "min_gap_rub": max(ZERO, -high),
            "max_gap_rub": max(ZERO, -low),
            "min_balance_without_uncommitted_rub": low,
            "max_balance_without_uncommitted_rub": high_without,
            # Even the largest plausible receipts need this funding to avert a gap.
            "depends_on_uncommitted": high_without < 0 <= high,
            "uncommitted_after_cut_rub": uncertain,
            "extra_interest_rub": extra_interest,
        }
    return result


def funding_report(records, *, as_of: date, scenarios: dict) -> dict:
    """Bounds at three dates, not a guarantee of liquidity on intervening days."""
    issuers, gaps, review, covered = {}, [], [], []
    if type(as_of) is not date or not isinstance(scenarios, dict) or not scenarios:
        gaps.append("missing_scenarios_or_date")
    if not isinstance(records, list) or not records:
        gaps.append("missing_funding_profiles")
    if not gaps:
        counts = Counter(
            r["issuer_id"]
            for r in records
            if isinstance(r, dict) and _positive_id(r.get("issuer_id"))
        )
        for index, record in enumerate(records):
            issuer = record.get("issuer_id") if isinstance(record, dict) else None
            if not _positive_id(issuer) or counts[issuer] != 1:
                gaps.append(f"invalid_or_duplicate_profile_at_{index}")
                continue
            try:
                start, cash, rows = _profile(record, as_of)
            except (ValueError, KeyError, TypeError, ArithmeticError):
                gaps.append(f"missing_or_invalid_funding_profile_for_{issuer}")
                continue
            cases = {}
            for idx, (code, shock) in enumerate(scenarios.items()):
                try:
                    cases[code] = _scenario(start, cash, rows, shock)
                except (ValueError, KeyError, TypeError, ArithmeticError):
                    gaps.append(f"invalid_funding_scenario_at_{idx}_for_{issuer}")
            if not cases:
                continue
            if len(cases) == len(scenarios):
                covered.append(issuer)
            issuers[str(issuer)] = {
                **{
                    k: record[k]
                    for k in ("issuer_id", "as_of", "source_url", "checked_on", "valid_until")
                },
                "scenarios": cases,
                "depends_on_uncommitted": any(
                    row["depends_on_uncommitted"]
                    for case in cases.values()
                    for row in case.values()
                ),
            }
            if any(row["max_gap_rub"] > 0 for case in cases.values() for row in case.values()):
                review.append(issuer)
    return {
        "issuers": issuers,
        "covered_issuers": sorted(covered),
        "review_issuers": sorted(review),
        "gaps": gaps,
    }
