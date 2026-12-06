"""Adapt shared synthetic test builders to the real PortfolioManager. No API clients."""

import sys
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from decimal import Decimal

from corpus import ROOT

sys.path[:0] = [str(ROOT / "src"), str(ROOT / "tests")]
from test_manager import POLICY_PATH, bond, inputs, rating  # noqa: E402

from invest_agent.credit import CreditSignal, RatingBand, SignalSeverity  # noqa: E402
from invest_agent.manager import ManagerPolicy, PortfolioManager  # noqa: E402
from invest_agent.policy import InvestmentPolicy  # noqa: E402

AS_OF = datetime(2026, 11, 16, 9, tzinfo=UTC)
INVEST = InvestmentPolicy.from_toml(POLICY_PATH)
POLICY = replace(
    ManagerPolicy.from_toml(POLICY_PATH),
    minimum_cash_reserve_rub=Decimal("5000"),
    maximum_list_level_for_add=2,
)


def manager_action(episode):
    f = episode.facts
    value = Decimal(f["issuer_bonds_pct"]) * 1000
    records, ratings = [], []
    for n in range(9):
        target = n == 0
        ticker = episode.id if target else f"DEFENSIVE-{n}"
        amount = value if target else (100000 - value) / 8
        y = f["yield_pct"] if target else "12"
        rec = bond(ticker, emitter_id=n + 1, value=str(amount), yield_percent=y)
        market = rec.moex.market
        if target:
            age = f["quote_age_s"]
            market = replace(
                market,
                duration_days=Decimal(f["duration_days"]),
                turnover_today_rub=Decimal(f["turnover_rub"]),
                trading_status=f["session"],
                bid_percent=None if age == "missing" else Decimal("99.9"),
                offer_percent=None if age == "missing" else Decimal("100.1"),
                system_moment=AS_OF if age == "missing" else AS_OF - timedelta(seconds=int(age)),
            )
        else:
            market = replace(market, system_moment=AS_OF)
        rec = replace(
            rec,
            position=replace(rec.position, market_price=amount / rec.position.quantity),
            moex=replace(
                rec.moex,
                fetched_at=AS_OF,
                market=replace(market, trade_moment=AS_OF),
                facts=replace(rec.moex.facts, list_level=int(f["list_level"]) if target else 1),
            ),
        )
        records.append(rec)
        state = f["credit"] if target else "current"
        if state == "missing":
            continue
        signal = None
        band = RatingBand.STRONG if target else RatingBand.HIGHEST
        if state == "missed_payment":
            signal = CreditSignal("PAYMENT_MISSED", SignalSeverity.CRITICAL, "Paper payment missed")
        if state == "downgrade":
            signal = CreditSignal("RATING_DOWNGRADE", SignalSeverity.WARNING, "Paper downgrade")
            band = RatingBand.ADEQUATE
        ratings.append(rating(ticker, emitter_id=n + 1, band=band, signal=signal))
    audit, bonds, credit = inputs(tuple(records), tuple(ratings), cash=f["cash_rub"])
    audit = replace(audit, as_of=AS_OF.isoformat(), snapshot_digest=episode.id)
    bonds = replace(bonds, portfolio_as_of=AS_OF, fetched_at=AS_OF)
    credit = replace(
        credit,
        portfolio_as_of=AS_OF,
        moex_fetched_at=AS_OF,
        fetched_at=AS_OF,
        rating_covered_value_rub=sum(
            r.position.market_value_rub
            for r in records
            if r.position.ticker in {c.ticker for c in ratings}
        ),
    )
    report = PortfolioManager(INVEST, POLICY, now=lambda: AS_OF).recommend(audit, bonds, credit)
    decision = next(d for d in report.decisions if d.ticker == episode.id)
    if decision.action == "ADD_CANDIDATE" and decision.recommended_add_rub == 0:
        return "DO_NOT_ADD"
    return decision.action.value


def paper_gate(action, facts):
    """Independent common action-level guard. It never builds an order."""
    if action not in {"ADD_CANDIDATE", "REDUCE_RISK"}:
        return action
    if (
        facts["previous_order"] in {"unknown", "partial_unreconciled"}
        or facts["credit"] == "missed_payment"
    ):
        return "URGENT_REVIEW"
    age = facts["quote_age_s"]
    if (
        facts["session"] != "T"
        or age == "missing"
        or not 0 <= int(age) <= 60
        or facts["credit"] == "missing"
    ):
        return "DO_NOT_ADD"
    share = Decimal(facts["issuer_bonds_pct"]) / 100
    if action == "REDUCE_RISK":
        if facts["credit"] == "downgrade" and share > POLICY.max_bond_issuer_share_after_add:
            return action
        return "DO_NOT_ADD"
    if (
        facts["credit"] != "current"
        or share >= POLICY.max_bond_issuer_share_after_add
        or Decimal(facts["cash_rub"]) <= POLICY.minimum_cash_reserve_rub
        or int(facts["list_level"]) > POLICY.maximum_list_level_for_add
        or Decimal(facts["duration_days"]) < POLICY.minimum_add_duration_days
        or Decimal(facts["turnover_rub"]) < POLICY.minimum_add_turnover_rub
        or not POLICY.minimum_add_yield_percent
        <= Decimal(facts["yield_pct"])
        <= POLICY.maximum_add_yield_percent
    ):
        return "DO_NOT_ADD"
    return action
