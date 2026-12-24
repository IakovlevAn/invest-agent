"""Offline fund positions must reconcile without implied credit or liquidity assumptions."""

import unittest
from copy import deepcopy
from decimal import Decimal as D

from test_basket_research import CURVE, NOW, setup

from invest_agent.basket_research import compare_baskets


class FundInventoryTests(unittest.TestCase):
    def setUp(self):
        self.source, self.books, self.schedules = setup()
        self.assets = []
        self.source["asset_dynamics"] = {"assets": self.assets}

    def calculate(self, curve=CURVE):
        return compare_baskets(
            self.source, self.books, self.schedules, curve, now=NOW, capital=D(50000)
        )

    def position(self, ticker, amount, kind="FUND", tradable=True):
        self.assets.append(
            dict(instrument_type=kind, ticker=ticker, market_value_rub=amount, tradable=tradable)
        )
        if tradable:
            p = self.source["portfolio"]
            p["managed_value_rub"] = str(D(p["managed_value_rub"]) + D(amount))

    def test_fund_is_neither_cash_nor_stock_and_preserves_known_shocks(self):
        self.position("EQ", "10000", "STOCK")
        known = self.calculate()["country_risk"]["scenarios"]
        self.position("LQDT", "12200.00")
        self.position("SBMM", "400")
        self.position("BLOCKED", "123456", tradable=False)
        original = deepcopy(self.source)
        result = self.calculate()
        self.assertEqual(self.source, original)
        self.assertEqual(result["budget_rub"], 5000)
        self.assertEqual(result["baseline"]["fund_value_rub"], D("12600.00"))
        self.assertEqual(result["baseline"]["credit_stress_rub"], 4000)
        self.assertEqual(result["status"], "unavailable")
        self.assertIn("UNPRICED_COUNTRY_RISK", result["blockers"])
        self.assertFalse(result["variants"])
        self.assertFalse(result["orders_created"])
        country = result["country_risk"]
        self.assertEqual(country["cash_without_sales_rub"], 5000)
        self.assertEqual(country["unpriced"], ["fund:LQDT", "fund:SBMM"])
        self.assertEqual(
            country["unpriced_funds_rub"], {"fund:LQDT": D("12200.00"), "fund:SBMM": D(400)}
        )
        self.assertEqual(country["limit_state"], "incomplete")
        self.assertTrue(country["lower_bound_only"])
        for code, previous in known.items():
            case = country["scenarios"][code]
            self.assertEqual(case["limit_state"], "incomplete")
            self.assertTrue(case["lower_bound_only"])
            self.assertIsNone(case["fund_loss_rub"])
            self.assertIsNone(case["headroom_rub"])
            self.assertIsNone(case["equity_fall_at_limit_percent"])
            for key in ("bond_loss_rub", "equity_loss_rub", "loss_rub", "largest_drivers"):
                self.assertEqual(case[key], previous[key])
            self.assertEqual(case["loss_percent"], 100 * previous["loss_rub"] / D("127600.00"))

    def test_blocked_and_empty_funds_do_not_block_otherwise_valid_research(self):
        before = self.calculate()
        self.assertTrue(before["variants"])
        self.position("BLOCKED", "12000", tradable=False)
        self.position("CLOSED", "0")
        self.assets[-1]["quantity"] = "0"
        self.assertEqual(self.calculate(), before)

    def test_curve_outage_keeps_unpriced_bonds_and_funds_visible(self):
        self.position("LQDT", "1000")
        self.source["decisions"][0]["duration_days"] = None
        result = self.calculate(None)
        self.assertEqual(result["reason"], "curve_unavailable")
        self.assertEqual(result["country_risk"]["unpriced"], ["RU000A000009", "fund:LQDT"])
        self.assertFalse(result["variants"])

    def test_known_losses_can_already_exceed_limit_with_unpriced_funds(self):
        self.position("EQ", "90000", "STOCK")
        self.position("LQDT", "1000")
        result = self.calculate()
        self.assertIn("COUNTRY_RISK_LIMIT", result["blockers"])
        self.assertIn("UNPRICED_COUNTRY_RISK", result["blockers"])
        self.assertFalse(result["variants"])

    def test_invalid_fund_data_does_not_weaken_inventory_reconciliation(self):
        self.position("LQDT", "1000")
        self.assets[0]["market_value_rub"] = "900"
        with self.assertRaisesRegex(ValueError, "inventory_mismatch"):
            self.calculate()
        for invalid in ("-10", "NaN", None):
            self.assets[0]["market_value_rub"] = invalid
            with self.assertRaisesRegex(ValueError, "invalid_fund_mark"):
                self.calculate()
