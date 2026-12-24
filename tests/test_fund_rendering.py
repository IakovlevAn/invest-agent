"""Offline display tests for a ruble-denominated fund purchase."""

import unittest
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from types import SimpleNamespace

from invest_agent.domain import InstrumentType, OrderIntent, OrderType, Side
from invest_agent.order_review import render_order_review
from invest_agent.trade_dialog import question_for


class FundRenderingTests(unittest.TestCase):
    def setUp(self):
        now = datetime(2026, 5, 12, 9, 15, tzinfo=UTC)
        self.order = OrderIntent(
            instrument_uid="BCS:TQBR:RU000A1014L8",
            ticker="LQDT",
            class_code="TQBR",
            instrument_type=InstrumentType.FUND,
            side=Side.BUY,
            order_type=OrderType.LIMIT,
            lots=6000,
            limit_price=Decimal("2.0100"),
            currency="RUB",
            lot_size=1,
            price_step=Decimal("0.0001"),
            estimated_cash_rub=Decimal("12060.0000"),
            quote_observed_at=now,
            order_valid_until=now + timedelta(minutes=10),
        )
        self.payload = {
            "orders": [self.order.canonical_payload()],
            "estimated_fee_reserve_rub": "12.06",
            "remaining_cash_rub": "13.5000",
        }

    def test_limit_is_rubles_per_unit_and_reserve_is_subtracted_once(self):
        card = render_order_review(self.payload)
        for expected in (
            "LQDT · RU000A1014L8",
            "6 000 шт.",
            "2,0100 ₽ за пай",
            "12 060,00 ₽",
            "12,06 ₽",
            "12 072,06 ₽",
            "Остаток после резерва — 1,44 ₽",
            "Доходность не рассчитана",
            "12.05.2026 12:15 МСК",
        ):
            self.assertIn(expected, card)
        for wrong in ("НКД", "номинал", "погашени", "купон", "%"):
            self.assertNotIn(wrong, card)

    def test_fund_return_requires_scenario_and_does_not_inherit_portfolio_yield(self):
        self.payload.pop("remaining_cash_rub")
        self.payload["available_cash_rub"] = "12073.50"
        self.payload["projected_annual_return"] = "0.18"
        order = self.payload["orders"][0]
        order["expected_yield_percent"] = "14.46"
        self.assertIn("не рассчитана", render_order_review(self.payload))
        order["expected_yield_basis"] = "При неизменном RUSFAR."
        card = render_order_review(self.payload)
        self.assertIn("14,46% годовых", card)
        self.assertIn("RUSFAR", card)
        self.assertIn("Остаток после резерва — 1,44 ₽", card)

    def test_missing_fee_does_not_appear_as_zero(self):
        self.payload.pop("estimated_fee_reserve_rub")
        card = render_order_review(self.payload)
        self.assertIn("резерв на комиссию и остаток после неё не рассчитаны", card.lower())
        self.assertNotIn("13,50 ₽", card)

    def test_question_keeps_exact_fund_limit_and_bond_percentage(self):
        for price, expected in (("2.0100", "2,0100"), ("2.16", "2,1600")):
            order = replace(self.order, limit_price=Decimal(price))
            self.assertEqual(
                question_for(SimpleNamespace(orders=(order,))),
                f"Покупаем RU000A1014L8 (6000 шт. до {expected} ₽ за пай)?",
            )
        bond = replace(
            self.order,
            instrument_uid="BCS:TQCB:RU000A000001",
            instrument_type=InstrumentType.BOND,
            limit_price=Decimal("99.50"),
        )
        self.assertEqual(
            question_for(SimpleNamespace(orders=(bond,))),
            "Покупаем RU000A000001 (6000 шт. до 99,50%)?",
        )
