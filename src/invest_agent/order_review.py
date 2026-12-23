"""Compact Russian order cards, preserving the distinction between yield and coupons."""

from __future__ import annotations

from datetime import datetime
from decimal import ROUND_HALF_UP, Decimal, InvalidOperation
from urllib.parse import quote, urlsplit
from zoneinfo import ZoneInfo


def render_order_review(payload: dict) -> str:
    """Render an existing public order list without fetching or changing any data."""
    orders = [item for item in payload.get("orders", []) if isinstance(item, dict)]
    if not orders:
        return "Список заявок пуст."
    if len(orders) == 1 and orders[0].get("instrument_type") == "STOCK":
        order = orders[0]
        if order.get("side") != "SELL":
            raise ValueError("unexpected equity order")
        return (
            f"Продажа {_text(order['ticker'])} · {_text(_isin(order))}\n"
            f"{order['quantity_units']} шт. от {_format(_number(order['limit_price']))} ₽ "
            f"за акцию. До комиссии — {_money(_cash(order, {}))}.\n"
            "Доходность не рассчитана. Будущая цена и дивиденды неизвестны."
        )
    if (
        len(orders) == 1
        and orders[0].get("instrument_type") == "FUND"
        and orders[0].get("side") == "BUY"
    ):
        return _fund_purchase(orders[0], payload)
    details = {
        item.get("isin"): item
        for item in payload.get("buy_bond_details", [])
        if isinstance(item, dict) and item.get("isin")
    }
    buys = [order for order in orders if order.get("side") == "BUY"]
    sells = [order for order in orders if order.get("side") == "SELL"]
    total_buy = _complete_sum([_cash(order, details.get(_isin(order), {})) for order in buys])
    total_sell = _complete_sum([_cash(order, details.get(_isin(order), {})) for order in sells])
    headline = "Список заявок"
    if buys:
        headline += f". Покупки с НКД: {_money(total_buy)}"
    if sells:
        headline += f". Продажи: {_money(total_sell)}"
    remaining = _number(payload.get("remaining_cash_rub"))
    available = _number(payload.get("available_cash_rub"))
    if remaining is None and available is not None and total_buy is not None:
        remaining = available - total_buy
    if remaining is not None:
        headline += f". Остаток после покупок: {_money(remaining)}"
    sections = [headline + "."]
    if buys:
        coupons = _complete_sum(
            [
                _number(
                    details.get(_isin(order), {}).get(
                        "scheduled_coupon_cash_next_12m_for_order_rub"
                    )
                )
                for order in buys
            ]
        )
        principal = _complete_sum(
            [
                _number(
                    details.get(_isin(order), {}).get(
                        "scheduled_principal_cash_next_12m_for_order_rub"
                    )
                )
                for order in buys
            ]
        )
        sections.append(
            f"На ближайшие 12 месяцев по покупкам: купоны — {_money(coupons)}; "
            f"возврат номинала — {_money(principal)} (не доход)."
        )
    for order in orders:
        detail = details.get(_isin(order), {})
        side = {"BUY": "Покупка", "SELL": "Продажа"}.get(order.get("side"), "Заявка")
        name = _text(detail.get("name") or order.get("name") or order.get("ticker") or "Бумага")
        title = f"**{side}: {name} · {_text(_isin(order))}**"
        units = _first_number(order, "quantity_units")
        if units is None:
            units = _first_number(detail, "quantity_units")
        limit = _first_number(order, "limit_price")
        if limit is None:
            limit = _first_number(detail, "clean_price_percent_of_face")
        mechanics = (
            f"{_format(units, places=0)} шт.; лимит {_format(limit)}% номинала. "
            f"Сумма с НКД: {_money(_cash(order, detail))}."
        )
        annual_yield = _first_number(detail, "effective_yield_percent", "expected_yield_percent")
        yield_line = (
            "Ожидаемая рыночная доходность: доходность не получена."
            if annual_yield is None
            else f"Ожидаемая рыночная доходность: {_format(annual_yield)}% годовых "
            "(оценка, не гарантирована)."
        )
        if detail.get("yield_basis"):
            yield_line += f" {_text(detail['yield_basis'])}."
            if annual_yield is not None:
                yield_line += (
                    " По рынку до налогов и комиссий. По лимитной цене отдельно не считали."
                )
        yield_line += _source(detail, payload)
        coupon_rate = _first_number(detail, "coupon_rate_percent")
        yield_line += (
            " Купонная ставка: не получена."
            if coupon_rate is None
            else f" Купонная ставка: {_format(coupon_rate)}% годовых от номинала."
        )
        payments = (
            "Купоны на 12 месяцев: "
            f"{_money(_number(detail.get('scheduled_coupon_cash_next_12m_for_order_rub')))}. "
            f"Ближайший купон: {_date(detail.get('next_coupon_date'))}, "
            f"{_money(_number(detail.get('next_coupon_cash_for_order_rub')))}. "
            f"Погашение: {_date(detail.get('maturity_date'))}."
        )
        principal = _number(detail.get("scheduled_principal_cash_next_12m_for_order_rub"))
        if principal is not None and principal > 0:
            payments += f" Возврат номинала на 12 месяцев: {_money(principal)} (не доход)."
        sections.append("\n\n".join((title, mechanics, yield_line, payments)))
    return "\n\n".join(sections)


def _fund_purchase(order: dict, payload: dict) -> str:
    """Fund limits are roubles per unit. The reported cash balance excludes fees."""
    amount = _number(order.get("estimated_cash_rub"))
    fee = _number(payload.get("estimated_fee_reserve_rub"))
    balance = _number(payload.get("remaining_cash_rub"))
    available = _number(payload.get("available_cash_rub"))
    if balance is None and available is not None and amount is not None:
        balance = available - amount
    limit = _number(order.get("limit_price"))
    price = f"лимит {_format(limit, places=4)} ₽ за пай" if limit is not None else "лимит не указан"
    units = _format(_number(order.get("quantity_units")), places=0)
    lines = [
        f"**Покупка {_text(order.get('ticker') or 'фонда')} · {_text(_isin(order))}**",
        f"{units} шт., {price}. Стоимость паёв — {_money(amount)}.",
    ]
    if fee is not None:
        lines.append(f"Резерв на комиссию — {_money(fee)}.")
        if amount is not None:
            lines.append(f"Всего с резервом — {_money(amount + fee)}.")
        if balance is not None:
            lines.append(f"Остаток после резерва — {_money(balance - fee)}.")
    else:
        lines.append("Резерв на комиссию и остаток после неё не рассчитаны.")
    estimate = _number(order.get("expected_yield_percent"))
    basis = order.get("expected_yield_basis")
    if estimate is None or not basis:
        lines.append("Доходность не рассчитана, нет полной оценки по сценарию ставок.")
    else:
        lines.append(f"Ориентировочная доходность — {_format(estimate)}% годовых. {_text(basis)}")
    observed = _market_time(order.get("quote_observed_at") or payload.get("observed_at"))
    if observed:
        lines.append(f"Котировка БКС от {observed}.")
    return "\n".join(lines)


def _number(value: object) -> Decimal | None:
    if value is None or isinstance(value, bool):
        return None
    try:
        parsed = Decimal(str(value))
    except (InvalidOperation, ValueError):
        return None
    return parsed if parsed.is_finite() else None


def _first_number(item: dict, *keys: str) -> Decimal | None:
    return next((number for key in keys if (number := _number(item.get(key))) is not None), None)


def _complete_sum(values: list[Decimal | None]) -> Decimal | None:
    if any(value is None for value in values):
        return None
    return sum((value for value in values if value is not None), Decimal("0"))


def _cash(order: dict, detail: dict) -> Decimal | None:
    amount = _first_number(order, "estimated_cash_rub")
    return amount if amount is not None else _first_number(detail, "dirty_purchase_cash_rub")


def _isin(order: dict) -> str:
    return str(
        order.get("isin")
        or str(order.get("instrument_uid", "")).rsplit(":", 1)[-1]
        or order.get("ticker")
        or "ISIN не получен"
    )


def _format(value: Decimal | None, *, places: int = 2) -> str:
    if value is None:
        return "не получено"
    quantum = Decimal("1").scaleb(-places)
    return (
        format(value.quantize(quantum, rounding=ROUND_HALF_UP), f",.{places}f")
        .replace(",", " ")
        .replace(".", ",")
    )


def _money(value: Decimal | None) -> str:
    return "не получено" if value is None else f"{_format(value)} ₽"


def _text(value: object) -> str:
    text = " ".join(str(value).split())
    for marker in ("\\", "*", "_", "[", "]", "|", "<", ">"):
        text = text.replace(marker, "\\" + marker)
    return text


def _date(value: object) -> str:
    if not value:
        return "дата не получена"
    try:
        return datetime.fromisoformat(str(value).replace("Z", "+00:00")).strftime("%d.%m.%Y")
    except ValueError:
        return _text(value)


def _source(detail: dict, payload: dict) -> str:
    sources = detail.get("sources") or {}
    market_url = sources.get("market") if isinstance(sources, dict) else None
    source = ""
    if isinstance(market_url, str) and urlsplit(market_url).scheme in {"https", "http"}:
        source = f"[MOEX]({quote(market_url, safe='/:?=&%')})"
    observed = next(
        (
            detail.get(key)
            for key in ("market_observed_at", "market_fetched_at", "fetched_at", "observed_at")
            if detail.get(key)
        ),
        None,
    ) or payload.get("observed_at")
    parts = [part for part in (source, _market_time(observed)) if part]
    return " Источник: " + ", ".join(parts) + "." if parts else ""


def _market_time(observed: object) -> str:
    if not observed:
        return ""
    try:
        moment = datetime.fromisoformat(str(observed).replace("Z", "+00:00"))
    except ValueError:
        return _text(observed)
    if moment.tzinfo is None:
        return _text(observed)
    return moment.astimezone(ZoneInfo("Europe/Moscow")).strftime("%d.%m.%Y %H:%M МСК")
