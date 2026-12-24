"""Single-issuer concentration review. Sizing uses weights, never a stress scenario."""

from decimal import ROUND_CEILING, Decimal

from invest_agent.brokers.bcs import MTSS_ISIN
from invest_agent.domain import InstrumentType, Side
from invest_agent.liquidity_fund import FEE_RESERVE
from invest_agent.portfolio import BcsPortfolioNormalizer, PortfolioContractError

MTS_ISSUER = 1352
LOT = 10


def holding(snapshot):
    rows = [p for p in snapshot.positions if p.ticker in {"MTSS", MTSS_ISIN}]
    if not snapshot.is_iis or len(rows) != 1:
        raise ValueError("one MTSS holding on the IIS is required")
    p = rows[0]
    if (
        p.instrument_type is not InstrumentType.STOCK
        or p.class_code != "TQBR"
        or p.currency != "RUB"
        or not p.tradable
        or p.locked_quantity
        or p.quantity <= 0
        or p.quantity != int(p.quantity)
        or p.market_value_rub <= 0
    ):
        raise ValueError("invalid or locked MTSS holding")
    return p


class MtssSettlementReader(BcsPortfolioNormalizer):
    """Do not sell shares already reduced in a later settlement balance."""

    def normalize(self, payload, *, is_iis):
        rows = payload.get("positions")
        if not isinstance(rows, list) or not all(isinstance(x, dict) for x in rows):
            raise PortfolioContractError("missing settlement balances")
        balances = []
        for term in ("T0", "T1", "T2"):
            part = [r for r in rows if r.get("term") == term]
            balances.append(super().normalize({"positions": part}, is_iis=is_iis))
        if len({(s.account_ref, holding(s).quantity) for s in balances}) != 1:
            raise PortfolioContractError("MTSS settlement balances have not reconciled")
        return balances[1]


def reduction(snapshot, risk_inputs, floor, target):
    p = holding(snapshot)
    issuers = {ticker: issuer for _, ticker, issuer, _, _ in risk_inputs}
    managed = snapshot.cash_rub
    group = p.market_value_rub
    for row in snapshot.positions:
        if not row.tradable:
            continue
        managed += row.market_value_rub
        if row.instrument_type is InstrumentType.BOND:
            if not issuers.get(row.ticker):
                raise ValueError("missing issuer for a bond in the IIS")
            if issuers[row.ticker] == MTS_ISSUER:
                group += row.market_value_rub
    if not 0 < target < 1 or not floor.is_finite() or floor <= 0 or group <= managed * target:
        raise ValueError("MTSS reduction is not indicated")
    mark = p.market_value_rub / p.quantity
    change = floor * (1 - FEE_RESERVE) - mark
    # group - units*mark <= target*(managed + units*change)
    lots = (group - target * managed) / ((mark + target * change) * LOT)
    units = LOT * int(lots.to_integral_value(rounding=ROUND_CEILING))
    if not 0 < units < p.available_quantity:
        raise ValueError("no partial lot reduction meets the concentration target")
    return units, group / managed, (group - units * mark) / (managed + units * change)


def valid_market(instrument, quote, book):
    return (
        instrument.is_mtss_moex
        and not instrument.is_blocked
        and quote.trading_is_open
        and quote.currency == "RUB"
        and (quote.ticker, quote.class_code) == (book.ticker, book.class_code) == ("MTSS", "TQBR")
        and quote.received_at is not None
        and book.received_at is not None
        and quote.bid
        and quote.offer
        and 0 < quote.bid < quote.offer
        and book.best_bid == quote.bid
        and book.best_offer == quote.offer
        and quote.bid % instrument.minimum_step == quote.offer % instrument.minimum_step == 0
    )


def valid_order(order):
    return (
        order.instrument_type is InstrumentType.STOCK
        and order.side is Side.SELL
        and order.instrument_uid == f"BCS:TQBR:{MTSS_ISIN}"
        and order.ticker == "MTSS"
        and order.class_code == "TQBR"
        and order.currency == "RUB"
        and order.lot_size == LOT
        and order.price_step == Decimal("0.05")
        and not order.broker_eligibility_check_required
        and order.limit_price is not None
        and order.limit_price == order.reference_price
        and order.estimated_cash_rub == order.limit_price * order.quantity_units
    )
