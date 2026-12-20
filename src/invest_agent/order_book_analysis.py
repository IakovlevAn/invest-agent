"""Decision-useful order-book summaries without changing order terms."""

from __future__ import annotations

from decimal import Decimal

from .brokers.bcs import BcsOrderBook
from .domain import Side


def summarize_order_book(
    book: BcsOrderBook,
    *,
    side: Side,
    limit_price: Decimal,
    requested_units: int,
    top_level_count: int = 5,
) -> dict[str, object]:
    """Describe visible liquidity at the approved limit; never resize the order."""
    if limit_price <= 0 or requested_units <= 0 or top_level_count <= 0:
        raise ValueError("limit, requested units and level count must be positive")
    levels = sorted(
        book.asks if side is Side.BUY else book.bids,
        key=lambda level: level.price,
        reverse=side is Side.SELL,
    )

    def within_limit(price: Decimal) -> bool:
        return price <= limit_price if side is Side.BUY else price >= limit_price

    eligible = [level for level in levels if within_limit(level.price)]
    visible_at_limit = sum(level.quantity for level in eligible)
    visible_total = sum(level.quantity for level in levels)
    remaining = requested_units
    filled = 0
    notional = Decimal("0")
    worst_price: Decimal | None = None
    for level in eligible:
        take = min(remaining, level.quantity)
        if take <= 0:
            break
        filled += take
        remaining -= take
        notional += level.price * take
        worst_price = level.price
    best_bid, best_offer = book.best_bid, book.best_offer
    spread = None if best_bid is None or best_offer is None else best_offer - best_bid
    midpoint = (
        None if best_bid is None or best_offer is None else (best_bid + best_offer) / Decimal("2")
    )
    spread_bps = (
        None
        if spread is None or midpoint is None or midpoint <= 0
        else spread / midpoint * Decimal("10000")
    )
    cumulative = 0
    top_levels = []
    for level in levels[:top_level_count]:
        cumulative += level.quantity
        top_levels.append(
            {
                "price": format(level.price, "f"),
                "quantity_units": level.quantity,
                "cumulative_quantity_units": cumulative,
                "within_limit": within_limit(level.price),
            }
        )
    if visible_at_limit >= requested_units:
        state = "FULLY_VISIBLE_AT_LIMIT"
    elif visible_at_limit:
        state = "PARTIALLY_VISIBLE_AT_LIMIT"
    else:
        state = "NO_VISIBLE_LIQUIDITY_AT_LIMIT"
    return {
        "ticker": book.ticker,
        "class_code": book.class_code,
        "side": side.value,
        "limit_price": format(limit_price, "f"),
        "requested_units": requested_units,
        "book_observed_at": book.observed_at.isoformat(),
        "best_bid": None if best_bid is None else format(best_bid, "f"),
        "best_offer": None if best_offer is None else format(best_offer, "f"),
        "spread_price": None if spread is None else format(spread, "f"),
        "spread_bps": None if spread_bps is None else format(spread_bps, "f"),
        "visible_side_units": visible_total,
        "visible_units_at_limit": visible_at_limit,
        "visible_fill_units": filled,
        "visible_unfilled_units": requested_units - filled,
        "visible_fill_share_percent": format(
            Decimal(filled) / Decimal(requested_units) * Decimal("100"), "f"
        ),
        "requested_share_of_visible_at_limit_percent": (
            None
            if visible_at_limit == 0
            else format(
                Decimal(requested_units) / Decimal(visible_at_limit) * Decimal("100"),
                "f",
            )
        ),
        "visible_weighted_average_price": (
            None if filled == 0 else format(notional / Decimal(filled), "f")
        ),
        "visible_worst_fill_price": (None if worst_price is None else format(worst_price, "f")),
        "liquidity_state": state,
        "top_levels": top_levels,
        "limitation": (
            "Displayed depth is a momentary snapshot; a resting limit order may fill later. "
            "The analysis never raises the approved limit or reduces the requested size."
        ),
    }
