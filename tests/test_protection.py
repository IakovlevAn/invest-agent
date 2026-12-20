from __future__ import annotations

import tempfile
import unittest
from dataclasses import replace
from datetime import timedelta
from decimal import Decimal
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import test_risk_context as context_tests
from test_manager import NOW, POLICY_PATH, bond, inputs, rating

from invest_agent.asset_dynamics import (
    AssetHistoricalValue,
    AssetPriceDynamics,
    PortfolioAssetDynamicsReport,
)
from invest_agent.brokers.bcs import BcsQuote
from invest_agent.credit import RatingBand
from invest_agent.domain import InstrumentType
from invest_agent.local_state import load_state, save_state, state_lock
from invest_agent.market.moex import MoexPricePoint
from invest_agent.protection import (
    ProtectionPolicy,
    assess_protection,
    historical_owned_references,
    merge_protective_context,
    run_protection,
)


class ProtectionTests(unittest.TestCase):
    def case(self, price="99", prices=None, base="100", **kwargs):
        prices = prices or ["100"] * 6
        record = bond("RISK", emitter_id=1, value="10000", yield_percent="25")
        history = tuple(
            AssetHistoricalValue(
                MoexPricePoint(
                    NOW.date() - timedelta(days=6 - i),
                    Decimal(p),
                    100,
                    Decimal("1000000"),
                    Decimal("1000"),
                    Decimal("5"),
                ),
                None,
                None,
            )
            for i, p in enumerate(prices)
        )
        asset = AssetPriceDynamics(
            "RISK",
            "test",
            InstrumentType.BOND,
            "TQCB",
            Decimal(10),
            Decimal(10000),
            Decimal(price),
            "PERCENT_OF_FACE",
            (),
            "WATCH",
            None,
            None,
            history,
        )
        inst = SimpleNamespace(
            isin="RISK", ticker="RISK", primary_board="TQCB", face_value=Decimal(1000)
        )
        quote = BcsQuote(
            "RISK",
            "TQCB",
            NOW,
            17,
            "RUB",
            Decimal(price),
            Decimal(price) + Decimal(".1"),
            Decimal(price),
            None,
            None,
            received_at=NOW,
        )
        anchor = {
            "price": base,
            "owned_since": (NOW - timedelta(days=30)).isoformat(),
            "basis": "HISTORICAL_OWNED_REFERENCE",
            **kwargs,
        }
        return asset, record, quote, inst, anchor

    def assess(self, *args, **kwargs):
        return assess_protection(*args, now=NOW, policy=ProtectionPolicy(), **kwargs)

    def test_owner_approved_thresholds_loaded(self):
        p = ProtectionPolicy.from_toml(POLICY_PATH)
        self.assertEqual(
            (
                p.attention_session,
                p.attention_five_sessions,
                p.protection_session,
                p.protection_five_sessions,
                p.exit_from_base,
            ),
            tuple(map(Decimal, ("-2", "-4", "-5", "-7", "-10"))),
        )

    def test_exact_daily_thresholds(self):
        for price, level in (("98", 1), ("95", 2), ("90", 3), ("98.01", 0)):
            with self.subTest(price=price):
                row, _ = self.assess(*self.case(price))
                self.assertEqual(row["level"], level)

    def test_five_traded_observations_not_calendar_days(self):
        row, _ = self.assess(*self.case("96", prices=["103", "100", "99", "98", "98", "97"]))
        self.assertEqual(Decimal(row["five_sessions_change_percent"]), -4)
        self.assertEqual(row["level"], 1)

    def test_five_session_protection(self):
        row, _ = self.assess(*self.case("93", prices=["101", "100", "98", "97", "96", "94"]))
        self.assertEqual(row["level"], 2)

    def test_early_review_receives_full_price_only_for_live_bid(self):
        asset, record, quote, instrument, anchor = self.case(price="99")
        instrument.accrued_interest = Decimal("5")
        quote = replace(quote, bid_yield=Decimal("17"))
        row, _ = self.assess(asset, record, quote, instrument, anchor)
        self.assertEqual(Decimal(row["dirty_bid_rub_per_unit"]), 995)
        self.assertEqual(row["bid_yield_percent"], "17")
        closed, _ = self.assess(
            asset, record, replace(quote, security_trading_status=0), instrument, anchor
        )
        self.assertNotIn("dirty_bid_rub_per_unit", closed)

    def test_closed_session_does_not_use_stale_bid(self):
        a, r, q, i, b = self.case("70", prices=["100", "100", "100", "100", "100", "99"])
        row, _ = self.assess(a, r, replace(q, security_trading_status=0), i, b)
        self.assertEqual(row["price_percent"], "99")
        self.assertEqual(row["level"], 0)

    def test_anchor_never_moves_down(self):
        *args, base = self.case("80", prices=["99", "97", "95", "92", "85", "81"])
        _, result = self.assess(*args, base)
        self.assertEqual(result["price"], "100")

    def test_two_closes_raise_base_single_spike_does_not(self):
        _, base = self.assess(*self.case("104", prices=["100", "100", "100", "100", "103", "104"]))
        self.assertEqual(base["price"], "103")
        _, spike = self.assess(*self.case("104", prices=["100", "100", "100", "100", "99", "105"]))
        self.assertEqual(spike["price"], "100")

    def test_hard_stop_latched_after_rebound(self):
        row, anchor = self.assess(*self.case("99", hard_breached=True))
        self.assertEqual(row["action"], "CRITICAL_REVIEW")
        self.assertTrue(anchor["hard_breached"])

    def test_owner_hold_exception_is_expiring_and_preserves_base(self):
        exception = {
            "owner_statement": "Держим до завтра",
            "rationale": "Проверяем выплату",
            "approved_at": (NOW - timedelta(minutes=1)).isoformat(),
            "valid_until": (NOW + timedelta(hours=1)).isoformat(),
        }
        row, anchor = self.assess(*self.case("80", hard_breached=True, hold_exception=exception))
        self.assertEqual(row["action"], "OWNER_HOLD_EXCEPTION")
        self.assertEqual(anchor["price"], "100")
        self.assertTrue(anchor["hard_breached"])
        exception["valid_until"] = (NOW - timedelta(seconds=1)).isoformat()
        row, _ = self.assess(*self.case("80", hard_breached=True, hold_exception=exception))
        self.assertEqual(row["action"], "CRITICAL_REVIEW")

    def test_missing_and_stale_quote_keep_existing_hard_stop(self):
        a, r, q, i, b = self.case(hard_breached=True)
        for quote in (None, replace(q, received_at=NOW - timedelta(seconds=120))):
            row, anchor = self.assess(a, r, quote, i, b)
            self.assertEqual(row["action"], "SOURCE_FAILURE")
            self.assertEqual(row["level"], 3)
            self.assertTrue(anchor["hard_breached"])

    def test_no_reference_never_bootstraps_at_current_price(self):
        a, r, q, i, _ = self.case("80")
        row, anchor = self.assess(a, r, q, i, None)
        self.assertIsNone(anchor)
        self.assertIsNone(row["base_change_percent"])
        self.assertTrue(row["limitations"])

    def test_amortization_and_owner_exit_avoid_duplicate_sells(self):
        a, r, q, i, b = self.case("80")
        i.face_value = Decimal("670")
        row, _ = self.assess(a, r, q, i, b)
        self.assertEqual(row["action"], "CASHFLOW_REVIEW")
        row, _ = self.assess(a, r, q, i, b, owner_exit=True)
        self.assertEqual(row["action"], "OWNER_EXIT_PENDING")

    def test_corporate_levels_exclude_ofz_and_unknown_coupon(self):
        a, r, q, i, b = self.case("80")
        r = replace(r, moex=replace(r.moex, facts=replace(r.moex.facts, name="ОФЗ 26238")))
        row, _ = self.assess(a, r, q, i, b)
        self.assertEqual(row["action"], "INDIVIDUAL_POLICY_REVIEW")

    def test_corrupt_state_does_not_reset_reference(self):
        with tempfile.TemporaryDirectory() as folder:
            p = Path(folder) / "state.json"
            p.write_text("not json")
            with self.assertRaises(ValueError):
                load_state(p)
            self.assertEqual(p.read_text(), "not json")

    def test_private_state_permissions_and_lock(self):
        with tempfile.TemporaryDirectory() as folder:
            p = Path(folder) / "state.json"
            save_state(p, {"schema_version": 1, "anchors": {}})
            self.assertEqual(p.stat().st_mode & 0o777, 0o600)
            with (
                state_lock(p.with_suffix(".lock")),
                self.assertRaises(TimeoutError),
                state_lock(p.with_suffix(".lock"), timeout=0.01),
            ):
                pass

    def test_only_successful_owned_history_can_seed_reference(self):
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            for n, success, price in ((1, False, "200"), (2, True, "100"), (3, True, "80")):
                p = root / str(n)
                save_state(
                    p / "run.json",
                    {"schema_version": 1, "status": "success" if success else "failed"},
                )
                save_state(
                    p / "summary.json",
                    {
                        "schema_version": 1,
                        "status": "success",
                        "observed_at": (NOW - timedelta(days=10 - n)).isoformat(),
                        "asset_dynamics": {
                            "assets": [
                                {
                                    "ticker": "RISK",
                                    "instrument_type": "BOND",
                                    "quantity": "10",
                                    "current_price": price,
                                    "current_price_unit": "PERCENT_OF_FACE",
                                }
                            ]
                        },
                    },
                )
            anchor = historical_owned_references(root, NOW.isoformat())["RISK"]
            self.assertEqual(anchor["price"], "100")

    def test_same_alert_is_quiet_but_further_two_point_loss_notifies(self):
        a, r, q, i, b = self.case("95")
        _, bonds, _ = inputs((r,), (rating("RISK", emitter_id=1, band=RatingBand.STRONG),))
        snapshot = SimpleNamespace(as_of=NOW, account_ref="test")
        dynamics = PortfolioAssetDynamicsReport(NOW.isoformat(), NOW.isoformat(), (a,), ())
        with (
            tempfile.TemporaryDirectory() as folder,
            patch("invest_agent.protection.historical_owned_references", return_value={"RISK": b}),
        ):
            root = Path(folder)

            def run(quote):
                return run_protection(
                    snapshot, bonds, dynamics, (quote,), (i,), ProtectionPolicy(), root
                )

            self.assertEqual(len(run(q)["new_alerts"]), 1)
            self.assertEqual(run(q)["new_alerts"], [])
            self.assertEqual(len(run(replace(q, bid=Decimal("93")))["new_alerts"]), 1)

    def test_hard_level_survives_market_explanation(self):
        manager, audit, bonds, _, _, _, context, report, _ = context_tests.ContextTests().case(
            end="70", corporate="70"
        )
        row, _ = self.assess(*self.case("70"))
        merged = merge_protective_context(context, {"alerts": [row]})
        changed = manager.apply_contextual_risk(report, audit, bonds, merged)
        decision = next(d for d in changed.decisions if d.isin == "RISK")
        self.assertEqual(decision.contextual_review["mode"], "CRITICAL_PROTECTION")
        self.assertIsNone(decision.contextual_review["default_exit_units"])
        self.assertEqual(decision.recommended_reduce_units, 0)
