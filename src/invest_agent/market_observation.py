"""BCS snapshot receipt time is distinct from its last market-event time."""

from datetime import datetime
from zoneinfo import ZoneInfo

from invest_agent.brokers.bcs import BcsOrderBook, BcsQuote


def validate_market_observation(
    observation: BcsQuote | BcsOrderBook, *, now: datetime, maximum_age_seconds: int
) -> None:
    # dateTime is the last update, not the HTTP response time. An unchanged
    # illiquid book can still be the current book returned by the live endpoint.
    received = observation.received_at or observation.observed_at
    age = (now - received).total_seconds()
    if age < -5 or age > maximum_age_seconds:
        raise ValueError("BCS quote/order book is stale: snapshot receipt expired")
    if (observation.observed_at - received).total_seconds() > 5 or (
        now - observation.observed_at
    ).total_seconds() < -5:
        raise ValueError("BCS market event is in the future")
    if observation.received_at is not None:
        market_zone = ZoneInfo("Europe/Moscow")
        if (
            observation.observed_at.astimezone(market_zone).date()
            != now.astimezone(market_zone).date()
        ):
            raise ValueError("BCS quote/order book is stale: previous trading date")
