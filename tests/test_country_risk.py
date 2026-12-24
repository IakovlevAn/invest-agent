"""Financial pressure tests are offline and independent of real holdings."""

import json
import tempfile
import unittest
from copy import deepcopy
from datetime import timedelta
from decimal import Decimal as D
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from test_basket_research import CURVE, NOW, TODAY, A, B, note, setup
from test_funding_stress import profile

from invest_agent.basket_research import DEFAULT_POLICY, _settings, compare_baskets
from invest_agent.country_risk import _bond_fall, validate
from invest_agent.paper import daily_paper


class JointScenarioTests(unittest.TestCase):
    def setUp(self):
        self.src, self.books, self.schedules = setup()
        self.ctx = {}
        self.settings = _settings(DEFAULT_POLICY)[-1]

    def calculate(self, curve=CURVE):
        return compare_baskets(
            self.src, self.books, self.schedules, curve, now=NOW, capital=D(5000), context=self.ctx
        )

    def stock(self, amount):
        self.src["portfolio"]["managed_value_rub"] = str(105000 + amount)
        self.src["asset_dynamics"] = {
            "assets": [
                dict(instrument_type="STOCK", ticker="X", market_value_rub=amount, tradable=True),
                dict(instrument_type="STOCK", ticker="Y", market_value_rub=900000, tradable=False),
                dict(instrument_type="FOREIGN_STOCK", ticker="Z", market_value_rub=900000),
            ]
        }
        self.ctx["equity_issuers"] = {"X": 9}

    def exposure(self, *channels):
        self.ctx["risk_profiles"] = {
            "9": {
                "sector": "transport",
                "channels": list(channels),
                "checked_on": TODAY.isoformat(),
                "valid_until": (TODAY + timedelta(days=1)).isoformat(),
                "status": "verified",
                "source_url": "https://issuer.example/report",
            }
        }

    def test_loss_before_and_after_is_coherent_and_excludes_blocked_assets(self):
        self.stock(10000)
        self.exposure("payments", "logistics")
        raw = deepcopy(self.src)
        result = self.calculate()
        country = result["country_risk"]
        self.assertEqual(self.src, raw)
        self.assertEqual(country["worst_scenario"], "escalation")
        case = country["scenarios"]["escalation"]
        self.assertEqual(case["equity_loss_rub"], 3300)
        self.assertAlmostEqual(
            case["equity_fall_at_limit_percent"] * 10000 / 100 + case["bond_loss_rub"],
            D("0.15") * 115000,
        )
        self.assertEqual(case["loss_rub"], case["equity_loss_rub"] + case["bond_loss_rub"])
        self.assertEqual(case["group_losses_rub"], {"issuer:9": case["loss_rub"]})
        for v in result["variants"].values():
            if "same_as" in v:
                continue
            for k, post in v["country_scenarios"].items():
                self.assertEqual(
                    post["loss_rub"], country["scenarios"][k]["loss_rub"] + post["added_loss_rub"]
                )
                self.assertLessEqual(post["loss_percent"], 15)
        self.assertTrue(result["variants"])

    def test_no_forced_mark_to_zero_when_market_stops(self):
        result = self.calculate()
        v = result["variants"]["higher_return"]
        freeze = v["country_scenarios"]["settlement_freeze"]
        self.assertLess(freeze["added_loss_rub"], v["cash_used_rub"])
        self.assertEqual(set(freeze["cash_if_exiting_new_lots_rub"].values()), {v["remaining_rub"]})
        delay = v["country_scenarios"]["escalation"]["cash_if_exiting_new_lots_rub"]
        self.assertEqual(delay["1"], v["remaining_rub"])
        self.assertGreater(delay["5"], delay["1"])
        self.assertLess(delay["5"], D(5000))

    def test_country_breach_prevents_new_research_allocation(self):
        self.stock(80000)
        result = self.calculate()
        self.assertIn("COUNTRY_RISK_LIMIT", result["blockers"])
        self.assertGreater(result["country_risk"]["worst_loss_percent"], 15)
        self.assertFalse(result["variants"])
        self.assertFalse(result["orders_created"])

    def test_unpriced_is_never_zero_risk_and_curve_outage_preserves_diagnostics(self):
        missing_curve = self.calculate(None)
        self.assertTrue(missing_curve["country_risk"]["scenarios"])
        self.assertEqual(missing_curve["status"], "unavailable")
        self.src["decisions"][0]["duration_days"] = None
        result = self.calculate()
        self.assertIn("UNPRICED_COUNTRY_RISK", result["blockers"])
        self.assertFalse(result["variants"])
        for case in result["country_risk"]["scenarios"].values():
            self.assertEqual(case["limit_state"], "incomplete")
            self.assertIsNone(case["headroom_rub"])
            self.assertTrue(case["lower_bound_only"])

    def test_floater_cannot_receive_fixed_rate_gain(self):
        self.src["rate_model"]["bonds"] = [dict(isin="RU000A000009", model_type="KEY_RATE_FLOATER")]
        result = self.calculate()["country_risk"]
        self.assertEqual(result["duration_proxies"], ["RU000A000009"])
        self.assertEqual(result["scenarios"]["recession"]["largest_drivers"][0]["curve_pp"], 0)

    def test_sector_and_group_link_stock_and_bond_without_double_count(self):
        self.stock(10000)
        self.exposure("demand")
        baseline = self.calculate()["country_risk"]["scenarios"]["escalation"]
        event = {**note("sector", "transport"), "channels": ["payments"], "event_id": "event-1"}
        self.ctx["observations"] = [{**event, "status": "unverified"}]
        self.assertEqual(self.calculate()["country_risk"]["scenarios"]["escalation"], baseline)
        self.ctx["observations"] = [event]
        updated = self.calculate()["country_risk"]["scenarios"]["escalation"]
        self.assertGreater(updated["bond_loss_rub"], baseline["bond_loss_rub"])
        self.assertGreater(updated["equity_loss_rub"], baseline["equity_loss_rub"])
        self.ctx["observations"].append({**event, "source_url": "https://another.example/news"})
        self.assertEqual(self.calculate()["country_risk"]["scenarios"]["escalation"], updated)

    def test_outdated_mapping_does_not_assert_coverage(self):
        self.exposure("payments")
        self.ctx["risk_profiles"]["9"]["valid_until"] = "2025-01-01"
        result = self.calculate()
        self.assertIn("9", result["country_risk"]["invalid_profile_keys"])
        self.assertIn("9", result["country_risk"]["profile_gaps"])
        self.assertIn("EXPOSURES_INCOMPLETE", result["blockers"])

    def test_gap_excludes_related_issuers_without_booking_issuer_deficit(self):
        self.ctx["groups"] = {"1": "joint", "2": "joint"}
        before = self.calculate()["country_risk"]["scenarios"]
        self.ctx["funding_profiles"] = [
            profile(
                issuer=1,
                as_of=TODAY.isoformat(),
                checked_on=TODAY.isoformat(),
                valid_until=TODAY.isoformat(),
                cash_rub=1,
            )
        ]
        result = self.calculate()
        self.assertEqual(result["country_risk"]["scenarios"], before)
        self.assertEqual(result["country_risk"]["funding"]["review_issuers"], [1])
        self.assertEqual(result["excluded"][A], "issuer_or_group_review")
        self.assertEqual(result["excluded"][B], "issuer_or_group_review")

    def test_zero_shock_and_invalid_limits(self):
        c = self.settings["scenarios"]["prolonged_war"]
        c.update(rates_short_pp=0, rates_long_pp=0, credit_pp=0, exposed_extra_pp=0)
        result = _bond_fall(self.src["decisions"][0], c, self.settings["credit_multipliers"], True)
        self.assertEqual(result["loss_fraction"], 0)
        c["bid_depth_left"] = D("1.01")
        with self.assertRaises(ValueError):
            validate(self.settings)

    def test_country_stop_cannot_open_an_independent_trial(self):
        self.src["account_ref"] = "test"
        simulated = {"status": "eligible", "comparison": {"yield_leader": {"isin": A}}}
        with (
            tempfile.TemporaryDirectory() as tmp,
            patch("invest_agent.paper_quotes.enrich_quotes", return_value={}),
            patch("invest_agent.paper.compare", return_value=simulated),
            patch(
                "invest_agent.basket_research.collect_research",
                return_value={"country_risk": {"limit_state": "over_budget"}},
            ),
        ):
            result = daily_paper(
                self.src,
                SimpleNamespace(new_bond_candidates=[]),
                SimpleNamespace(positions=[]),
                [],
                None,
                None,
                D(5000),
                Path(tmp) / "history",
                60,
            )
        self.assertIsNone(result["trial"])
        self.assertEqual(result["screen"]["status"], "conditional")
        json.dumps(result)
