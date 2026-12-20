from __future__ import annotations

import unittest
from datetime import date
from decimal import Decimal

from invest_agent.funding_stress import funding_report

TODAY = date(2026, 12, 20)
BASE = {
    "rates_short_pp": Decimal("0"),
    "fx_depreciation": Decimal("0"),
    "refinancing_cut": Decimal("0"),
    "collection_delay_days": 0,
}
SHOCK = {
    "rates_short_pp": Decimal("10"),
    "fx_depreciation": Decimal("0.20"),
    "refinancing_cut": Decimal("0.5"),
    "collection_delay_days": 0,
    "equity_shock": Decimal("0.35"),  # Unrelated scenario fields must not affect cash.
}


def profile(issuer=123, **changes):
    amounts = {
        "collections_rub": "100",
        "operating_outflows_rub": "80",
        "principal_due_rub": "130",
        "base_interest_rub": "20",
        "floating_rub_days": "36500",
        "net_fx_payments_rub": "60",
        "fx_collections_rub": "40",
        "committed_rub": "40",
        "uncommitted_rub": "100",
    }
    return {
        "issuer_id": issuer,
        "cash_rub": "110",
        "source_url": "https://issuer.example/statement",
        "status": "verified",
        "as_of": TODAY.isoformat(),
        "checked_on": TODAY.isoformat(),
        "valid_until": "2027-01-03",
        "horizons": {day: amounts.copy() for day in ("30", "90", "365")},
        **changes,
    }


def run(records, **shocks):
    return funding_report(records, as_of=TODAY, scenarios=shocks or {"normal": BASE})


class FundingStressTests(unittest.TestCase):
    def test_base_does_not_repeat_cumulative_funding_debt_or_interest(self):
        result = run([profile()], normal=BASE, adverse=SHOCK)
        self.assertEqual(result["gaps"], [])
        self.assertEqual(result["covered_issuers"], [123])
        self.assertEqual(result["review_issuers"], [123])
        self.assertTrue(result["issuers"]["123"]["depends_on_uncommitted"])
        cases = result["issuers"]["123"]["scenarios"]
        for day in ("30", "90", "365"):
            # 110 opening + 100 collections + 40 firm - 80 - 130 - 20.
            normal = cases["normal"][day]
            self.assertEqual(normal["min_balance_rub"], 20)
            self.assertEqual(normal["max_balance_rub"], 120)
            self.assertFalse(normal["depends_on_uncommitted"])
            self.assertEqual(normal["status"], "covered")
            row = cases["adverse"][day]
            # Lose 12 in FX costs and 10 interest. Only the upper bound includes 50 in funding.
            self.assertEqual(row["min_balance_rub"], -2)
            self.assertEqual(row["max_balance_rub"], 48)
            self.assertEqual(row["min_balance_without_uncommitted_rub"], -2)
            self.assertEqual(row["max_balance_without_uncommitted_rub"], -2)
            self.assertTrue(row["depends_on_uncommitted"])
            self.assertEqual(row["status"], "possible_gap")
            self.assertEqual((row["min_gap_rub"], row["max_gap_rub"]), (0, 2))
            self.assertEqual(row["extra_interest_rub"], 10)
        self.assertEqual(cases["normal"]["30"]["date"], "2027-01-19")
        self.assertEqual(cases["normal"]["365"]["date"], "2027-12-20")

    def test_delay_bounds_never_assume_a_daily_collection_pattern(self):
        short = {**SHOCK, "collection_delay_days": 1}
        long = {**SHOCK, "collection_delay_days": 30}
        result = run([profile()], short=short, long=long)
        self.assertEqual(result["review_issuers"], [123])
        cases = result["issuers"]["123"]["scenarios"]
        first = cases["short"]["30"]
        self.assertEqual(first["status"], "possible_gap")
        self.assertEqual((first["min_gap_rub"], first["max_gap_rub"]), (0, 110))
        delayed = cases["long"]["30"]
        self.assertEqual(delayed["status"], "gap")
        # All collections and their FX uplift of 8 are delayed, leaving gross FX costs of 20.
        self.assertEqual((delayed["min_gap_rub"], delayed["max_gap_rub"]), (60, 110))
        self.assertFalse(delayed["depends_on_uncommitted"])
        self.assertEqual(cases["long"]["90"]["status"], "possible_gap")
        self.assertEqual(cases["long"]["90"]["min_balance_rub"], -2)
        self.assertEqual(run([profile()], short=short)["review_issuers"], [123])

    def test_only_optimistic_bound_can_close_gap_with_provisional_funding(self):
        data = profile(cash_rub=40)
        result = run(
            [data],
            possible={**BASE, "refinancing_cut": "0.5"},
            denied={**BASE, "refinancing_cut": "1"},
        )
        self.assertEqual(result["review_issuers"], [123])
        cases = result["issuers"]["123"]["scenarios"]
        row = cases["possible"]["30"]
        self.assertEqual((row["min_balance_rub"], row["max_balance_rub"]), (-50, 0))
        self.assertTrue(row["depends_on_uncommitted"])
        self.assertEqual(row["status"], "possible_gap")
        denied = cases["denied"]["30"]
        self.assertEqual((denied["min_balance_rub"], denied["max_balance_rub"]), (-50, -50))
        self.assertFalse(denied["depends_on_uncommitted"])
        self.assertEqual(denied["status"], "gap")
        self.assertEqual(run([data])["review_issuers"], [123])
        self.assertEqual(run([profile()])["review_issuers"], [])

    def test_collection_timing_alone_is_not_dependence_on_uncommitted_funding(self):
        result = run([profile()], delayed={**BASE, "collection_delay_days": 1})
        row = result["issuers"]["123"]["scenarios"]["delayed"]["30"]
        self.assertEqual(row["status"], "possible_gap")
        self.assertFalse(row["depends_on_uncommitted"])
        self.assertEqual(row["max_balance_without_uncommitted_rub"], 20)
        self.assertEqual(result["review_issuers"], [123])

    def test_net_exporter_and_complete_cut_leave_committed_lines_intact(self):
        data = profile()
        for h in data["horizons"].values():
            h.update(net_fx_payments_rub="-40")
        result = run([data], fx={**SHOCK, "refinancing_cut": 1, "rates_short_pp": -1})
        row = result["issuers"]["123"]["scenarios"]["fx"]["30"]
        self.assertEqual(row["min_balance_rub"], 29)  # 120 - 100 + 8 + 1
        self.assertEqual(row["uncommitted_after_cut_rub"], 0)

    def test_late_maturity_and_missing_profile_do_not_hide_an_issuer_gap(self):
        data = profile(5)
        data["horizons"]["365"]["principal_due_rub"] = "500"
        result = run([data, profile(2), profile(3, cash_rub=None)])
        self.assertEqual(result["review_issuers"], [5])
        self.assertEqual(result["covered_issuers"], [2, 5])
        self.assertEqual(result["issuers"]["5"]["scenarios"]["normal"]["365"]["min_gap_rub"], 250)
        self.assertTrue(result["gaps"])

    def test_reject_incomplete_inconsistent_stale_and_unverified_profiles(self):
        missing, lower, invalid, exposure = profile(), profile(), profile(), profile()
        del missing["horizons"]["30"]["base_interest_rub"]
        lower["horizons"]["90"]["committed_rub"] = 39
        invalid["horizons"]["365"]["principal_due_rub"] = "NaN"
        exposure["horizons"]["30"]["fx_collections_rub"] = 101
        for records in (
            None,
            [],
            [None],
            [profile(), profile()],
            [profile(True)],
            [missing],
            [lower],
            [invalid],
            [exposure],
            [profile(horizons={})],
            [profile(status="unverified")],
            [profile(source_url="https://t.me/channel/1")],
            [profile(source_url="https://issuer.example/doc?signature=never-echo")],
            [profile(checked_on="2026-12-21")],
            [profile(valid_until="2026-12-19")],
            [profile(as_of="2026-11-20")],
            [profile(as_of="2026-12-21")],
        ):
            with self.subTest(records=records):
                result = run(records)
                self.assertTrue(result["gaps"])
                self.assertEqual(result["covered_issuers"], [])
                self.assertEqual(result["issuers"], {})
                self.assertNotIn("never-echo", str(result))

    def test_incomplete_or_impossible_shocks_are_explicit_gaps(self):
        for shock in (
            {},
            {**BASE, "collection_delay_days": False},
            {**BASE, "refinancing_cut": 1.01},
            {**BASE, "fx_depreciation": -1},
            {**BASE, "rates_short_pp": "NaN"},
            {**BASE, "rates_short_pp": -21},
        ):
            with self.subTest(shock=shock):
                result = run([profile()], bad=shock)
                self.assertTrue(result["gaps"])
                self.assertFalse(result["covered_issuers"])

    def test_incomplete_scenario_does_not_hide_deficit_in_other_scenarios(self):
        result = run([profile()], missing={}, stop={**SHOCK, "refinancing_cut": 1})
        self.assertTrue(result["gaps"])
        self.assertEqual(result["covered_issuers"], [])
        self.assertEqual(result["review_issuers"], [123])
        self.assertEqual(set(result["issuers"]["123"]["scenarios"]), {"stop"})
