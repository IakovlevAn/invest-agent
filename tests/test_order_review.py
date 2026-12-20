from __future__ import annotations

import unittest

from invest_agent.order_review import render_order_review


def order(isin="RU000A000001", cash="1010.10"):
    return {
        "instrument_uid": f"BCS:TQCB:{isin}",
        "ticker": isin,
        "side": "BUY",
        "quantity_units": 10,
        "lots": 10,
        "limit_price": "99.95",
        "estimated_cash_rub": cash,
    }


def detail(isin="RU000A000001", **overrides):
    return {
        "isin": isin,
        "name": "Тестовая облигация",
        "effective_yield_percent": "18.75",
        "coupon_rate_percent": "12.5",
        "scheduled_coupon_cash_next_12m_for_order_rub": "125.10",
        "scheduled_principal_cash_next_12m_for_order_rub": "500.10",
        "next_coupon_date": "2026-10-15",
        "next_coupon_cash_for_order_rub": "10.10",
        "maturity_date": "2028-09-05",
        "market_observed_at": "2026-09-05T15:02:00Z",
        "sources": {"market": "https://iss.moex.com/test"},
        **overrides,
    }


class OrderReviewTests(unittest.TestCase):
    def test_yield_and_coupon_are_distinct_and_source_time_is_displayed(self):
        text = render_order_review({"orders": [order()], "buy_bond_details": [detail()]})
        self.assertIn("Ожидаемая рыночная доходность: 18,75% годовых", text)
        self.assertIn("Купонная ставка: 12,50% годовых от номинала", text)
        self.assertIn("оценка, не гарантирована", text)
        self.assertIn("05.09.2026 18:02 МСК", text)
        self.assertIn("[MOEX](https://iss.moex.com/test)", text)
        self.assertIn("15.10.2026, 10,10 ₽", text)
        self.assertIn("Погашение: 05.09.2028", text)
        self.assertIn("500,10 ₽ (не доход)", text)

    def test_zero_coupon_and_zero_yield_are_not_missing(self):
        text = render_order_review(
            {
                "orders": [order()],
                "buy_bond_details": [
                    detail(
                        effective_yield_percent="0",
                        coupon_rate_percent="0",
                        scheduled_coupon_cash_next_12m_for_order_rub="0",
                        next_coupon_cash_for_order_rub="0",
                    )
                ],
            }
        )
        self.assertIn("Ожидаемая рыночная доходность: 0,00% годовых", text)
        self.assertIn("Купонная ставка: 0,00%", text)
        self.assertIn("Купоны на 12 месяцев: 0,00 ₽", text)
        self.assertNotIn("доходность не получена", text)

    def test_missing_yield_is_explicit_even_when_coupons_exist(self):
        text = render_order_review(
            {
                "orders": [order()],
                "buy_bond_details": [detail(effective_yield_percent=None)],
            }
        )
        self.assertIn("доходность не получена", text)
        self.assertIn("Купоны на 12 месяцев: 125,10 ₽", text)
        self.assertNotIn("Ожидаемая рыночная доходность: 0,00%", text)

    def test_totals_use_decimal_and_cards_never_render_a_wide_table(self):
        payload = {
            "orders": [order(), order("RU000A000002", "2020.20")],
            "buy_bond_details": [detail(), detail("RU000A000002")],
            "available_cash_rub": "4000.40",
            "proposal_digest": "secret-digest",
        }
        text = render_order_review(payload)
        self.assertIn("Покупки с НКД: 3 030,30 ₽", text)
        self.assertIn("Остаток после покупок: 970,10 ₽", text)
        self.assertIn("купоны — 250,20 ₽", text)
        self.assertIn("возврат номинала — 1 000,20 ₽ (не доход)", text)
        self.assertEqual(text.count("**Покупка:"), 2)
        self.assertNotIn("|", text)
        self.assertNotIn("secret-digest", text)
        self.assertNotIn("подтвержд", text)

    def test_incomplete_schedule_does_not_produce_a_partial_total(self):
        text = render_order_review(
            {
                "orders": [order(), order("RU000A000002")],
                "buy_bond_details": [detail()],
            }
        )
        self.assertIn("по покупкам: купоны — не получено", text)
        self.assertIn("доходность не получена", text)

    def test_explicit_remaining_cash_and_expected_yield_fallback(self):
        text = render_order_review(
            {
                "orders": [order()],
                "buy_bond_details": [
                    detail(effective_yield_percent=None, expected_yield_percent="19")
                ],
                "remaining_cash_rub": "123.45",
                "available_cash_rub": "9999",
            }
        )
        self.assertIn("Остаток после покупок: 123,45 ₽", text)
        self.assertIn("Ожидаемая рыночная доходность: 19,00% годовых", text)

    def test_empty_order_list_is_explicit(self):
        self.assertEqual(render_order_review({}), "Список заявок пуст.")


if __name__ == "__main__":
    unittest.main()
