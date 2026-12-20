from __future__ import annotations

import json
import stat
import tempfile
import unittest
from datetime import UTC, datetime
from decimal import Decimal
from pathlib import Path
from unittest.mock import patch

from invest_agent.history import (
    compare_snapshots,
    comparisons,
    decode,
    load_history,
    normalize_summary,
    record_recommendation,
)

NOW = datetime(2026, 9, 5, 10, 0, tzinfo=UTC)


def payload(observed_at="2026-09-05T10:00:00+00:00"):
    return {
        "portfolio_as_of": observed_at,
        "portfolio": {
            "total_value_rub": "1000.03",
            "managed_value_rub": "1000.03",
            "cash_rub": "100",
            "bond_value_rub": "600.03",
            "current_comparable_bond_yield_percent": "18.8",
            "comparable_yield_coverage_share": "1",
        },
        "decisions": [
            {
                "ticker": "00123",
                "isin": "RU0000000010",
                "market_value_rub": "600.03",
                "available_units": "3",
                "stress_loss_fraction": "0.07",
                "broad_rating_band": "STRONG",
            }
        ],
        "asset_dynamics": {
            "assets": [
                {
                    "ticker": "00123",
                    "name": "Bond",
                    "market_value_rub": "600.03",
                    "instrument_type": "BOND",
                    "quantity": "3",
                    "current_price": "20",
                    "current_price_unit": "PERCENT_OF_FACE",
                },
                {
                    "ticker": "STOCK",
                    "name": "Stock",
                    "market_value_rub": "300",
                    "instrument_type": "STOCK",
                    "quantity": "10",
                },
            ]
        },
        "data_failures": [],
    }


class HistoryTests(unittest.TestCase):
    def test_bookkeeping_only_rows_are_never_ranked_or_reported_as_sales(self):
        before, after = payload(), payload()
        after["asset_dynamics"]["assets"][1].update(tradable=False)
        point = normalize_summary(after)
        self.assertTrue(point["coverage"]["all_assets"])
        self.assertFalse(point["assets"]["STOCK"]["tradable"])
        changes = compare_snapshots(point, normalize_summary(before))["asset_changes"]
        self.assertEqual(changes["removed"], [])
        self.assertEqual(changes["largest_positive"], [])
        with tempfile.TemporaryDirectory() as tmp:
            run = record_recommendation(json.dumps(after).encode(), Path(tmp), now=NOW)
            saved = decode(Path(run["files"]["summary"]).read_bytes())
            self.assertEqual([x["ticker"] for x in saved["largest_positions"]], ["00123"])

    def test_decimal_stress_and_identifiers_are_exact(self):
        point = normalize_summary(payload())
        self.assertEqual(point["metrics"]["credit_stress_rub"], Decimal("42.0021"))
        self.assertIn("00123", point["assets"])
        self.assertTrue(point["coverage"]["all_assets"])

    def test_missing_rating_is_unknown_not_zero_or_total_loss(self):
        raw = payload()
        raw["decisions"][0].update(broad_rating_band=None, stress_loss_fraction="1")
        raw["risk"] = {
            "conservative_credit_stress_loss_rub_derived": "600.03",
            "source_gap_value_rub": "600.03",
        }
        point = normalize_summary(raw)
        self.assertIsNone(point["metrics"]["credit_stress_rub"])
        self.assertFalse(point["coverage"]["credit_stress"])

    def test_legacy_bond_coverage_does_not_make_equities_new_positions(self):
        old = payload("2026-09-04T10:00:00+00:00")
        del old["asset_dynamics"]
        old["bond_positions"] = old.pop("decisions")
        diff = compare_snapshots(normalize_summary(payload()), normalize_summary(old))
        self.assertEqual(diff["asset_changes"]["added"], [])
        self.assertEqual(diff["asset_changes"]["removed"], [])
        self.assertFalse(diff["asset_changes"]["coverage_complete"])

    def test_actual_added_issue_requires_matching_complete_coverage(self):
        old = payload()
        old["asset_dynamics"]["assets"][0]["ticker"] = "OLD"
        self.assertEqual(
            compare_snapshots(normalize_summary(payload()), normalize_summary(old))[
                "asset_changes"
            ]["added"],
            ["00123"],
        )

    def test_price_units_must_match_and_zero_quantity_is_preserved(self):
        before, current = payload(), payload()
        current["asset_dynamics"]["assets"][0].update(quantity="0", current_price_unit="RUB")
        diff = compare_snapshots(normalize_summary(current), normalize_summary(before))
        row = diff["asset_changes"]["quantity_changes"][0]
        self.assertEqual(row["quantity_change"], Decimal("-3"))
        self.assertIsNone(row["current_price_change"])

    def test_dod_and_wow_use_observation_and_moscow_calendar_dates(self):
        raw_dates = [
            "2026-08-29T20:59:59+00:00",
            "2026-08-29T21:00:00+00:00",
            "2026-09-05T09:30:00+00:00",
            "2026-09-05T11:00:00+00:00",
        ]
        points = [normalize_summary(payload(d)) for d in raw_dates]
        diff = comparisons(normalize_summary(payload()), points)
        self.assertEqual(diff["DoD"]["baseline_observed_at"], raw_dates[2])
        self.assertEqual(diff["WoW"]["baseline_observed_at"], raw_dates[0])

    def test_legacy_reported_stress_requires_complete_coverage(self):
        source = payload()
        source.pop("decisions")
        source["risk"] = {
            "credit_stress_loss_rub_derived_covered": "42.0021",
            "stress_calculation_coverage_share": "0.9999999999999998",
        }
        self.assertEqual(
            normalize_summary(source)["metrics"]["credit_stress_rub"], Decimal("42.0021")
        )
        source["risk"]["stress_calculation_coverage_share"] = "0.9"
        self.assertIsNone(normalize_summary(source)["metrics"]["credit_stress_rub"])

    def test_private_archive_keeps_exact_json_and_reads_back(self):
        raw = json.dumps(payload(), ensure_ascii=False, indent=4).encode() + b"\n"
        with tempfile.TemporaryDirectory() as tmp:
            result = record_recommendation(raw, Path(tmp), now=NOW, report_md="Решение сегодня.")
            self.assertEqual(result["status"], "success")
            directory = Path(result["directory"])
            self.assertEqual((directory / "recommendation.json").read_bytes(), raw)
            for path in directory.iterdir():
                self.assertEqual(stat.S_IMODE(path.stat().st_mode), 0o600)
            point = load_history(Path(tmp))[0]
            self.assertEqual(point["metrics"]["credit_stress_rub"], Decimal("42.0021"))
            self.assertIn("00123", point["assets"])

    def test_invalid_runs_never_publish_successful_summary_or_private_error_data(self):
        empty = payload()
        empty["asset_dynamics"] = {}
        empty["decisions"] = []
        missing = payload()
        del missing["portfolio"]["cash_rub"]
        secret = payload()
        secret["password"] = "DO-NOT-LEAK"
        missing_risk = payload()
        missing_risk["decisions"][0]["broad_rating_band"] = None
        bad_cases = [
            b"{}",
            b"{bad",
            json.dumps(payload("2026-09-04T10:00:00Z")).encode(),
            json.dumps(empty).encode(),
            json.dumps(missing).encode(),
            json.dumps(secret).encode(),
            json.dumps(missing_risk).encode(),
            b'{"value": NaN}',
        ]
        for raw in bad_cases:
            with self.subTest(raw=raw[:20]), tempfile.TemporaryDirectory() as tmp:
                result = record_recommendation(raw, Path(tmp), now=NOW)
                directory = Path(result["directory"])
                self.assertEqual(result["status"], "failed")
                self.assertFalse((directory / "summary.json").exists())
                self.assertEqual(load_history(Path(tmp)), [])
                self.assertNotIn("DO-NOT-LEAK", (directory / "run.json").read_text())

    def test_loader_ignores_summary_with_failed_or_missing_run(self):
        with tempfile.TemporaryDirectory() as tmp:
            result = record_recommendation(json.dumps(payload()).encode(), Path(tmp), now=NOW)
            run_path = Path(result["directory"]) / "run.json"
            run = decode(run_path.read_bytes())
            run["status"] = "failed"
            run_path.write_text(json.dumps(run))
            self.assertEqual(load_history(Path(tmp)), [])

    def test_render_failure_never_publishes_successful_summary(self):
        with (
            tempfile.TemporaryDirectory() as tmp,
            patch("invest_agent.charts.render_series", side_effect=OSError("private detail")),
        ):
            result = record_recommendation(json.dumps(payload()).encode(), Path(tmp), now=NOW)
            directory = Path(result["directory"])
            self.assertEqual(result["status"], "failed")
            self.assertFalse((directory / "summary.json").exists())
            self.assertNotIn("private detail", (directory / "run.json").read_text())


if __name__ == "__main__":
    unittest.main()
