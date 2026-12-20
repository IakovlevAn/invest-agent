from __future__ import annotations

import tempfile
import unittest
from decimal import Decimal
from pathlib import Path
from xml.etree import ElementTree

from test_history import payload

from invest_agent.charts import daily_points, render_series
from invest_agent.history import comparisons, normalize_summary


class ChartTests(unittest.TestCase):
    def test_blocked_assets_are_excluded_from_both_chart_sets(self):
        raw = payload()
        positions = raw["asset_dynamics"]["assets"]
        positions[1].update(tradable=False, name="FrozenStock")
        positions.append(
            dict(
                positions[1],
                ticker="OLD",
                name="ForeignHold",
                instrument_type="FOREIGN_STOCK",
                tradable=True,
            )
        )
        for asset in positions:
            asset["history"] = [
                {"trade_date": day, "close_price": "100", "fixed_quantity_clean_value_rub": "300"}
                for day in ("2026-09-03", "2026-09-04")
            ]
        point = normalize_summary(raw)
        self.assertEqual(len(point["assets"]), 3)
        with tempfile.TemporaryDirectory() as tmp:
            files = render_series([point], Path(tmp))
            self.assertEqual(len(files["asset_charts"]), 1)
            self.assertEqual(len(list(Path(tmp).glob("asset-*.svg"))), 1)
            for path in Path(tmp).iterdir():
                self.assertNotIn("FrozenStock", path.read_text())
                self.assertNotIn("ForeignHold", path.read_text())

    def test_prior_blocked_day_is_a_gap_after_trading_resumes(self):
        points = []
        for day in (3, 4, 5):
            raw = payload(f"2026-09-0{day}T10:00:00Z")
            raw["asset_dynamics"]["assets"][1]["tradable"] = day != 4
            points.append(normalize_summary(raw))
        with tempfile.TemporaryDirectory() as tmp:
            files = render_series(points, Path(tmp))
            asset = ElementTree.parse(files["asset_charts"][1])
            ns = {"s": "http://www.w3.org/2000/svg"}
            self.assertEqual(len(asset.findall(".//s:circle", ns)), 2)
            self.assertEqual(len(asset.findall(".//s:polyline", ns)), 0)

    def test_market_curves_connect_real_trading_days_without_account_snapshots(self):
        raw = payload()
        stock = raw["asset_dynamics"]["assets"][1]
        stock["history"] = [
            {
                "trade_date": "2026-08-28",
                "close_price": "29",
                "fixed_quantity_clean_value_rub": "290",
            },
            {
                "trade_date": "2026-08-31",
                "close_price": "30",
                "fixed_quantity_clean_value_rub": "300",
            },
            {
                "trade_date": "2026-09-04",
                "close_price": "31",
                "fixed_quantity_clean_value_rub": "310",
            },
        ]
        point = normalize_summary(raw)
        with tempfile.TemporaryDirectory() as tmp:
            files = render_series([point], Path(tmp))
            ns = {"s": "http://www.w3.org/2000/svg"}
            chart = ElementTree.parse(files["assets"])
            self.assertEqual(len(chart.findall(".//s:polyline", ns)), 1)
            self.assertEqual(len(chart.findall(".//s:circle", ns)), 3)
            self.assertEqual(Path(files["portfolio-dynamics"]).name, "market-dynamics.svg")
            self.assertIn("snapshots.html", Path(files["index"]).read_text())
            self.assertIn("сегодняшнее", Path(files["index"]).read_text())

    def test_amortization_does_not_become_pure_price_return(self):
        raw = payload()
        bond = raw["asset_dynamics"]["assets"][0]
        bond["history"] = [
            {
                "trade_date": "2026-09-03",
                "close_price": "57.6",
                "face_value": "1000",
                "fixed_quantity_clean_value_rub": "1728",
            },
            {
                "trade_date": "2026-09-04",
                "close_price": "86",
                "face_value": "670",
                "fixed_quantity_clean_value_rub": "1728.6",
            },
        ]
        with tempfile.TemporaryDirectory() as tmp:
            files = render_series([normalize_summary(raw)], Path(tmp))
            self.assertIn("номинал менялся", Path(files["assets"]).read_text())
            self.assertNotIn("+49", Path(files["assets"]).read_text())

    def test_calendar_spacing_uses_latest_moscow_daily_point_and_preserves_gaps(self):
        times = ["2026-09-01T20:00:00Z", "2026-09-01T20:30:00Z", "2026-09-03T21:30:00Z"]
        points = [normalize_summary(payload(t)) for t in times]
        daily = daily_points(points)
        self.assertEqual(
            [str(day) for day, _ in daily], ["2026-09-01", "2026-09-02", "2026-09-03", "2026-09-04"]
        )
        self.assertEqual(daily[0][1]["observed_at"], times[1])
        self.assertIsNone(daily[1][1])
        self.assertIsNone(daily[2][1])

    def test_series_gaps_and_partial_stress_are_never_connected(self):
        points = [normalize_summary(payload(f"2026-09-0{day}T10:00:00Z")) for day in (1, 2, 4, 5)]
        points[1]["metrics"]["credit_stress_rub"] = None
        with tempfile.TemporaryDirectory() as tmp:
            files = render_series(points, Path(tmp), comparisons(points[-1], points[:-1]))
            chart = ElementTree.parse(files["credit-stress"])
            ns = {"s": "http://www.w3.org/2000/svg"}
            # Sep 1 is an isolated dot; missing Sep 2/3 cannot bridge to Sep 4/5.
            self.assertEqual(len(chart.findall(".//s:polyline", ns)), 1)
            self.assertEqual(len(chart.findall(".//s:circle", ns)), 3)
            self.assertIn("Сейчас", Path(files["credit-stress"]).read_text())

    def test_separate_assets_panels_have_one_series_and_safe_labels(self):
        raw = payload()
        raw["asset_dynamics"]["assets"][0]["name"] = '<script>alert("x")</script>'
        point = normalize_summary(raw)
        with tempfile.TemporaryDirectory() as tmp:
            files = render_series([point], Path(tmp))
            self.assertEqual(len(files["asset_charts"]), 2)
            for path in files["asset_charts"]:
                doc = ElementTree.parse(path)
                self.assertEqual(len(doc.findall(".//{http://www.w3.org/2000/svg}circle")), 1)
                self.assertNotIn("<script>", Path(path).read_text())
            html = Path(files["index"]).read_text()
            self.assertNotIn("https://", html)
            self.assertIn("30-дневного", html)
            self.assertIn("нет точки сравнения", html)
            self.assertIn("assets.svg", files["assets"])

    def test_risk_percent_values_are_labeled_as_percent(self):
        point = normalize_summary(payload())
        point["metrics"]["credit_stress_share"] = Decimal("0.1234")
        with tempfile.TemporaryDirectory() as tmp:
            files = render_series([point], Path(tmp))
            self.assertIn("12,34 %", Path(files["credit-stress-share"]).read_text())


if __name__ == "__main__":
    unittest.main()
