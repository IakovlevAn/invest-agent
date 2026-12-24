"""Scenario valuation of one lot from a complete, fixed-rate RUB cash-flow schedule."""

from collections.abc import Mapping
from dataclasses import asdict
from datetime import date
from decimal import ROUND_HALF_UP, Decimal, DecimalException, localcontext

from invest_agent.market import moex

ZERO = Decimal(0)
ONE = Decimal(1)
YEAR = Decimal(365)
KOPECK = Decimal("0.01")


def _number(value, reason):
    try:
        amount = Decimal(str(value))
    except (DecimalException, ValueError, TypeError):
        raise ValueError(reason) from None
    if not amount.is_finite():
        raise ValueError(reason)
    return amount


def _day(value):
    if type(value) is date:
        return value
    try:
        return date.fromisoformat(value)
    except (ValueError, TypeError):
        raise ValueError("schedule_date") from None


def _tables(schedule):
    """Support MoexBondSchedule, its JSON serialization and complete ISS tables."""
    if isinstance(schedule, moex.MoexBondSchedule):
        schedule = asdict(schedule)
    if not isinstance(schedule, Mapping):
        raise ValueError("schedule")
    tables = {}
    secid, isin = schedule.get("secid"), schedule.get("isin")
    for name, parse in (
        ("coupons", moex._coupon),
        ("amortizations", moex._amortization),
        ("offers", moex._offer),
    ):
        rows = schedule.get(name)
        if isinstance(rows, Mapping):
            try:
                rows = moex._table(schedule, name)
                if f"{name}.cursor" in schedule:
                    cursor = moex._table(schedule, f"{name}.cursor")
                    if (
                        len(cursor) != 1
                        or cursor[0]["INDEX"] != 0
                        or cursor[0]["TOTAL"] != len(rows)
                    ):
                        raise ValueError("incomplete_schedule")
            except (moex.MoexContractError, KeyError, TypeError):
                raise ValueError("schedule") from None
        if not isinstance(rows, (list, tuple)):
            raise ValueError("schedule")
        tables[name] = []
        for row in rows:
            if not isinstance(row, Mapping):
                raise ValueError("schedule")
            if "secid" in row or "isin" in row:
                secid = secid or row.get("secid")
                isin = isin or row.get("isin")
                try:
                    row = asdict(parse(row, secid, isin))
                except moex.MoexContractError:
                    raise ValueError("schedule") from None
            tables[name].append(row)
    return tables


def _payment(row, reason):
    if row.get("currency") not in ("RUB", "SUR"):
        raise ValueError("currency")
    amounts = {_number(row[k], reason) for k in ("value", "value_rub") if row.get(k) is not None}
    if len(amounts) != 1 or min(amounts) <= ZERO:
        raise ValueError(reason)
    return amounts.pop()


def _future(rows, field, as_of):
    future = {}
    for row in rows:
        day = _day(row.get(field))
        if day > as_of:
            if day in future:
                raise ValueError("duplicate_payment")
            future[day] = row
    return future


def _check_face(row, face, outstanding, payment, *, coupon_days=None):
    """ISS can repeat the current face across future amortizing periods.

    Never synthesize amounts from rates. Accept that display convention only
    with independently matching cash amounts on the correct principal basis.
    """
    stated = _number(row.get("face_value"), "face")
    if stated not in (outstanding, face):
        raise ValueError("face")
    if coupon_days is not None:
        if stated == outstanding:
            return
        rate = _number(row.get("annual_percent"), "coupon_rate")
        expected = outstanding * rate * coupon_days / (100 * YEAR)
    else:
        if row.get("initial_face_value") is None or row.get("value_percent") is None:
            if stated == outstanding:
                return
            raise ValueError("principal")
        initial = _number(row["initial_face_value"], "face")
        expected = initial * _number(row["value_percent"], "principal") / 100
    if expected.quantize(KOPECK, rounding=ROUND_HALF_UP) != payment:
        raise ValueError("inconsistent_payment")


def _cashflows(schedule, as_of, face, units, horizon_days):
    tables = _tables(schedule)
    for offer in tables["offers"]:
        if not offer.get("offer_date") or any(
            _day(offer[k]) >= as_of
            for k in ("offer_date", "offer_start_date", "offer_end_date")
            if offer.get(k) is not None
        ):
            raise ValueError("unverified_offer")
    coupons = _future(tables["coupons"], "coupon_date", as_of)
    principal = _future(tables["amortizations"], "amortization_date", as_of)
    if not principal:
        raise ValueError("principal")
    if not coupons or max(coupons) != max(principal):
        raise ValueError("incomplete_schedule")
    initial_faces = {
        _number(row["initial_face_value"], "face")
        for row in principal.values()
        if row.get("initial_face_value") is not None
    }
    if len(initial_faces) > 1 or any(initial < face for initial in initial_faces):
        raise ValueError("face")

    rate = previous_date = None
    outstanding = face
    flows = []
    for day in sorted(coupons.keys() | principal.keys()):
        days = (day - as_of).days
        coupon = redemption = ZERO
        if day in coupons:
            row = coupons[day]
            start = _day(row.get("start_date"))
            first_gap = previous_date is None and start > as_of
            if start >= day or first_gap or (previous_date is not None and start != previous_date):
                raise ValueError("coupon_gap")
            previous_date = day
            if row.get("record_date") is not None:
                record = _day(row["record_date"])
                if record <= as_of or record > day or (record - as_of).days <= horizon_days < days:
                    raise ValueError("coupon_entitlement")
            current = _number(row.get("annual_percent"), "coupon_rate")
            if current <= ZERO or (rate is not None and current != rate):
                raise ValueError("coupon_rate")
            rate = current
            coupon = _payment(row, "coupon")
            _check_face(row, face, outstanding, coupon, coupon_days=(day - start).days)
        if day in principal:
            row = principal[day]
            redemption = _payment(row, "principal")
            _check_face(row, face, outstanding, redemption)
            if redemption > outstanding:
                raise ValueError("principal")
            outstanding -= redemption
        flows.append((days, coupon * units, redemption * units))
    if outstanding != ZERO:
        raise ValueError("principal")
    return flows, max(principal).isoformat()


def _growth_factor(flows, ask):
    # Positive payments imply one root. Solve for a daily discount factor to
    # keep all powers integral during bisection and support negative yields.
    def present_value(discount):
        return sum((coupon + principal) * discount**days for days, coupon, principal in flows)

    low, high = ZERO, ONE
    if present_value(ONE) == ask:
        return ONE
    while present_value(high) < ask:
        low, high = high, high * 2
    for _ in range(120):
        mid = (low + high) / 2
        if present_value(mid) < ask:
            low = mid
        else:
            high = mid
    if abs(present_value(high) - ask) > ask * Decimal("1e-24"):
        raise ValueError("irr")
    return high**-365


def price_lot(
    schedule: moex.MoexBondSchedule | Mapping,
    *,
    as_of: date,
    ask: Decimal,
    bid: Decimal,
    units: int,
    face: Decimal,
    horizon_days: int,
    fee_rate: Decimal,
    reinvest_percent: Decimal,
    shifts: dict[str, Decimal],
) -> dict:
    """Return gross effective yield and scenario P&L in RUB for one lot.

    ACT/365, no settlement lag or taxes. Dirty ask and bid are per lot. Each
    shift is in percentage points of annual effective yield. Reinvest all
    received flows at the stated effective rate through the horizon. Keep
    today's spread per ruble of remaining face and charge the fractional fee
    on purchase and sale only. No sale after redemption. No default modeled.
    The caller checks instrument type, identity and quote freshness separately.
    """
    if (
        type(as_of) is not date
        or type(units) is not int
        or units <= 0
        or type(horizon_days) is not int
        or horizon_days < 0
        or not isinstance(shifts, dict)
        or not shifts
    ):
        raise ValueError("inputs")
    ask, bid = _number(ask, "quote"), _number(bid, "quote")
    face = _number(face, "face")
    fee_rate = _number(fee_rate, "fee")
    reinvest_percent = _number(reinvest_percent, "reinvestment")
    if not ZERO < bid <= ask:
        raise ValueError("quote")
    if face <= ZERO:
        raise ValueError("face")
    if not ZERO <= fee_rate < ONE or reinvest_percent <= -100:
        raise ValueError("inputs")
    try:
        with localcontext() as ctx:
            ctx.prec = 38
            flows, maturity = _cashflows(schedule, as_of, face, units, horizon_days)
            growth = _growth_factor(flows, ask)
            entry = ask * (ONE + fee_rate)
            coupons = principal = reinvested = ZERO
            remaining = []
            for days, income, capital in flows:
                if days <= horizon_days:
                    coupons += income
                    principal += capital
                    period = (horizon_days - days) / YEAR
                    reinvested += (income + capital) * (ONE + reinvest_percent / 100) ** period
                else:
                    remaining.append((days - horizon_days, income + capital))
            par = face * units
            spread = (ask - bid) * (par - principal) / par
            pnl, exit_bid = {}, {}
            for scenario, shift in shifts.items():
                factor = growth + _number(shift, "shift") / 100
                if factor <= ZERO:
                    raise ValueError("shift")
                pv = sum((amount / factor ** (days / YEAR) for days, amount in remaining), ZERO)
                exit_bid[scenario] = pv - spread
                if remaining and exit_bid[scenario] <= ZERO:
                    raise ValueError("exit_price")
                pnl[scenario] = reinvested + exit_bid[scenario] * (ONE - fee_rate) - entry
            return {
                "yield_percent": (growth - ONE) * 100,
                "entry_rub": entry,
                "pnl_rub": pnl,
                "coupon_rub": coupons,
                "principal_rub": principal,
                "reinvestment_rub": reinvested - coupons - principal,
                "exit_bid_rub": exit_bid,
                "maturity": maturity,
            }
    except DecimalException:
        raise ValueError("numeric_range") from None
