"""Read-only, top-of-book bounds for virtual bond positions. No order submission."""

import re
from collections import Counter
from datetime import datetime, timedelta
from decimal import Decimal
from time import monotonic
from zoneinfo import ZoneInfo

from invest_agent.broker_checks import BcsTradeCheck, _build_check
from invest_agent.brokers.bcs import BcsQuote
from invest_agent.domain import Side
from invest_agent.market_observation import validate_market_observation

_MOSCOW = ZoneInfo("Europe/Moscow")
_ISIN = re.compile(r"[A-Z]{2}[A-Z0-9]{9}[0-9]")
_MAX_EXITS = 2
_MAX_ENTRIES = 12 - _MAX_EXITS


def _unavailable(reason):
    return {
        "status": "unavailable",
        "reason": reason,
        "board": None,
        "received_at": None,
        "face_rub": None,
        "accrued_rub": None,
        "lot_units": None,
        "max_buy_lots": None,
        "bid_lot_rub": None,
        "ask_lot_rub": None,
        "bid_lots": None,
        "ask_lots": None,
    }


def _fresh(observation, now, max_age):
    received = observation.received_at
    if (
        not 0 < max_age < float("inf")
        or now.utcoffset() is None
        or received is None
        or received.utcoffset() is None
        or observation.observed_at.utcoffset() is None
        or received.astimezone(_MOSCOW).date() != now.astimezone(_MOSCOW).date()
    ):
        raise ValueError("missing receipt or wrong trading day")
    validate_market_observation(observation, now=now, maximum_age_seconds=max_age)


def _quote(check: BcsTradeCheck) -> BcsQuote:
    if (
        check.catalog_found is not True
        or check.broker_catalog_available is not True
        or check.blockers != ()
        or check.instrument_blocked is not False
        or check.trading_is_open is not True
        or check.trading_status != 17
        or not check.bcs_ticker
        or not check.class_code
        or check.recommendation_ticker != check.bcs_ticker
        or (check.side is Side.BUY and check.available_for_unqualified is not True)
        or type(check.lot_size) is not int
        or check.lot_size <= 0
    ):
        raise ValueError("unavailable instrument")
    values = (
        check.face_value,
        check.accrued_interest,
        check.minimum_price_step,
        check.bid,
        check.offer,
    )
    if (
        not all(isinstance(v, Decimal) and v.is_finite() for v in values)
        or check.face_value <= 0
        or check.accrued_interest < 0
        or not 0 < check.bid < check.offer
        or check.minimum_price_step <= 0
        or check.bid % check.minimum_price_step
        or check.offer % check.minimum_price_step
    ):
        raise ValueError("invalid indication")
    # _build_check already requires RUB for both the instrument and its quote.
    return BcsQuote(
        ticker=check.bcs_ticker,
        class_code=check.class_code,
        currency="RUB",
        observed_at=datetime.fromisoformat(check.quote_observed_at),
        received_at=datetime.fromisoformat(check.quote_received_at),
        security_trading_status=check.trading_status,
        bid=check.bid,
        offer=check.offer,
        last=check.last,
        bid_yield=None,
        offer_yield=check.offer_yield_percent,
    )


def _dirty(check, price):
    return (price * check.face_value / 100 + check.accrued_interest) * check.lot_size


def _entry_units(row, check):
    units = row["standalone_capacity"]["max_units"]
    if (
        type(units) is not int
        or units <= 0
        or units % check.lot_size
        or row.get("units", check.lot_size) != check.lot_size
        or Decimal(row.get("ask_percent_of_face", check.offer)) != check.offer
        or row.get("received_at", check.quote_received_at) != check.quote_received_at
        or row.get("quote_at", check.quote_observed_at) != check.quote_observed_at
    ):
        raise ValueError("inconsistent capacity")
    cost = _dirty(check, check.offer)
    spread = cost - _dirty(check, check.bid)
    total = cost * (units // check.lot_size)
    if (
        Decimal(row.get("dirty_lot_rub", cost)) != cost
        or Decimal(row.get("round_trip_spread_rub", spread)) != spread
        or Decimal(row["standalone_capacity"].get("dirty_rub", total)) != total
    ):
        raise ValueError("inconsistent price")
    return units


def _bounds(check, quote, book, units):
    if (
        (book.ticker, book.class_code) != (quote.ticker, quote.class_code)
        or book.received_at < quote.received_at
        or len(book.bids) != 1
        or len(book.asks) != 1
    ):
        raise ValueError("inconsistent book")
    bid, ask = book.bids[0], book.asks[0]
    if (
        bid.price != quote.bid
        or ask.price != quote.offer
        or any(
            type(level.quantity) is not int or level.quantity < check.lot_size
            for level in (bid, ask)
        )
    ):
        raise ValueError("inconsistent price or insufficient depth")
    # BCS quantity is in securities. Only whole lots at this level are visible.
    bid_lots, ask_lots = bid.quantity // check.lot_size, ask.quantity // check.lot_size
    return {
        "status": "ok",
        "reason": None,
        "ticker": book.ticker,
        "board": book.class_code,
        "received_at": book.received_at.isoformat(),
        "observed_at": book.observed_at.isoformat(),
        "quote_received_at": quote.received_at.isoformat(),
        "quote_observed_at": quote.observed_at.isoformat(),
        "face_rub": str(check.face_value),
        "accrued_rub": str(check.accrued_interest),
        "bid_lot_rub": str(_dirty(check, bid.price)),
        "ask_lot_rub": str(_dirty(check, ask.price)),
        "lot_units": check.lot_size,
        "bid_lots": bid_lots,
        "ask_lots": ask_lots,
        "max_buy_lots": min(units // check.lot_size, ask_lots) if units else None,
    }


def _read_books(requests, client, access_token, now, started, max_age, limit):
    def current():
        return now + timedelta(seconds=monotonic() - started)

    result, observed = {}, {}
    pairs = Counter((c.bcs_ticker, c.class_code) for c, _ in requests.values() if c)
    for isin, (check, row) in requests.items():
        result[isin] = _unavailable("Нет однозначной свежей котировки в открытой сессии")
        if not check or pairs[check.bcs_ticker, check.class_code] != 1:
            continue
        try:
            quote = _quote(check)
            _fresh(quote, current(), max_age)
            units = _entry_units(row, check) if row is not None else None
        except (ValueError, TypeError, KeyError, AttributeError, ArithmeticError):
            continue
        if limit <= 0:
            result[isin] = _unavailable("Достигнут лимит проверяемых выпусков")
            continue
        limit -= 1
        try:
            book = client.fetch_order_book(
                access_token,
                ticker=quote.ticker,
                class_code=quote.class_code,
                depth=1,
            )
            _fresh(book, current(), max_age)
            result[isin] = _bounds(check, quote, book, units)
            observed[isin] = (quote, book)
        except Exception:
            # Do not expose broker errors or interrupt the primary portfolio report.
            result[isin] = _unavailable("Стакан недоступен или расходится с котировкой")
    # A slow response for another issue can invalidate an earlier pair.
    finished = current()
    for isin, pair in observed.items():
        try:
            for observation in pair:
                _fresh(observation, finished, max_age)
        except (TypeError, ValueError):
            result[isin] = _unavailable("За время проверки котировка или стакан устарели")
    return result


def enrich_quotes(review, checks, bonds, client, access_token, *, now, max_age) -> dict[str, dict]:
    """Reuse BUY indications and cap each independent virtual entry at visible depth."""
    started = monotonic()
    requests = {}
    buys = [c for c in checks or () if isinstance(c, BcsTradeCheck) and c.side is Side.BUY]
    for group in ("new_issue_comparisons", "held_issue_comparisons"):
        for row in review.get(group) or ():
            if not isinstance(row, dict) or not row.get("standalone_capacity"):
                continue
            isin = row.get("isin")
            if not isinstance(isin, str) or not _ISIN.fullmatch(isin):
                continue
            matches = [c for c in buys if c.isin == isin]
            check = matches[0] if len(matches) == 1 and isin not in requests else None
            if check and group == "held_issue_comparisons":
                positions = [
                    p.position for p in getattr(bonds, "positions", ()) if p.moex.facts.isin == isin
                ]
                if (
                    len(positions) != 1
                    or not positions[0].tradable
                    or positions[0].ticker != check.bcs_ticker
                    or positions[0].class_code != check.class_code
                ):
                    check = None
            requests[isin] = (check, row)
    return _read_books(requests, client, access_token, now, started, max_age, _MAX_ENTRIES)


def exit_quotes(isins, client, access_token, *, now, max_age) -> dict[str, dict]:
    """Read SELL indications for at most two prior virtual holdings supplied by the caller."""
    started = monotonic()
    selected = tuple(
        dict.fromkeys(i for i in isins or () if isinstance(i, str) and _ISIN.fullmatch(i))
    )[:_MAX_EXITS]
    if not selected:
        return {}
    requests = dict.fromkeys(selected, (None, None))
    try:
        instruments = client.fetch_instruments_by_isins(access_token, selected)
        pairs = [(i.ticker, i.primary_board) for i in instruments]
        unique = {
            i.isin: i
            for i in instruments
            if i.isin in selected
            and pairs.count((i.ticker, i.primary_board)) == 1
            and sum(j.isin == i.isin for j in instruments) == 1
            and i.primary_board in {board.class_code for board in i.boards}
            and i.is_ruble_bond
            and not i.is_blocked
        }
        targets = tuple((i.ticker, i.primary_board) for i in unique.values())
        quotes = client.fetch_quotes(access_token, targets) if targets else ()
        for isin, instrument in unique.items():
            key = (instrument.ticker, instrument.primary_board)
            matches = [q for q in quotes if (q.ticker, q.class_code) == key]
            if len(matches) == 1:
                check = _build_check(
                    isin=isin,
                    recommendation_ticker=instrument.ticker,
                    side=Side.SELL,
                    target_amount_rub=Decimal(0),
                    instrument=instrument,
                    quotes={key: matches[0]},
                )
                requests[isin] = (check, None)
    except Exception:
        return {isin: _unavailable("Не удалось проверить выпуск и котировку") for isin in selected}
    return _read_books(requests, client, access_token, now, started, max_age, _MAX_EXITS)
