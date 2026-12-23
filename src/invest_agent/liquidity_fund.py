"""Cash and identity conventions for an owner-selected MOEX LQDT purchase."""

from decimal import Decimal

from invest_agent.brokers.bcs import BcsInstrument, BcsOrderBook, BcsQuote
from invest_agent.domain import InstrumentType, PortfolioSnapshot

FEE_RESERVE = Decimal("0.001")


def lqdt_contract(instrument: BcsInstrument) -> bool:
    return (
        instrument.is_lqdt_moex
        and instrument.lot_size == 1
        and instrument.minimum_step == Decimal("0.0001")
        and instrument.face_value == instrument.accrued_interest == 0
        and not instrument.is_blocked
        and not instrument.is_qualified_only
        and instrument.available_for_unqualified
    )


def lqdt_market(quote: BcsQuote, book: BcsOrderBook, step: Decimal) -> bool:
    """A limit may rest. Require a live, unambiguous price reference in rubles."""
    return (
        quote.received_at is not None
        and book.received_at is not None
        and (quote.ticker, quote.class_code) == (book.ticker, book.class_code) == ("LQDT", "TQBR")
        and quote.trading_is_open
        and quote.currency == "RUB"
        and quote.bid is not None
        and quote.offer is not None
        and quote.bid.is_finite()
        and quote.offer.is_finite()
        and 0 < quote.bid < quote.offer
        and quote.bid == book.best_bid
        and quote.offer == book.best_offer
        and quote.bid % step == quote.offer % step == 0
        and all(level.quantity > 0 for level in (*book.asks, *book.bids))
    )


def affordable_units(cash: Decimal, limit_rub: Decimal) -> int:
    """Compute size before proposal creation. Never resize a persisted request."""
    if not cash.is_finite() or not limit_rub.is_finite() or cash < 0 or limit_rub <= 0:
        raise ValueError("invalid cash or price for LQDT")
    return int(cash // (limit_rub * (1 + FEE_RESERVE)))


def fund_exposure(snapshot: PortfolioSnapshot) -> Decimal:
    """Without a credit rating, bound exposure by the full value of the units."""
    return sum(
        (
            p.market_value_rub
            for p in snapshot.positions
            if p.tradable and p.instrument_type is InstrumentType.FUND
        ),
        Decimal(0),
    )
