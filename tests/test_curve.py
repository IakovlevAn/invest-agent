from __future__ import annotations

import unittest
from datetime import date
from decimal import Decimal
from unittest.mock import Mock, patch

from invest_agent.curve import CBR_CURVE_URL, fetch_curve, rate_at
from invest_agent.http import HttpResponse

AS_OF = date(2026, 12, 20)
TABLE = """
<table class="data spaced"><tr>
  <th rowspan="2">Дата</th><th colspan="12">Срок до погашения, лет</th>
</tr><tr>
  <th>0,25</th><th>0,5</th><th>0,75</th><th>1</th><th>2</th><th>3</th>
  <th>5</th><th>7</th><th>10</th><th>15</th><th>20</th><th>30</th>
</tr>{rows}</table>"""
ROW = """
<tr>
  <td><a href="zcyc/?DateTo=18.12.2026">18.12.2026</a></td>
  <td>14,56</td><td>14,37</td><td>14,39</td><td>14,52</td><td>15,38</td><td>16,13</td>
  <td>17,01</td><td>17,40</td><td>17,56</td><td>17,64</td><td>17,70</td><td>17,85</td>
</tr>"""
OLDER = ROW.replace("18.12.2026", "17.12.2026").replace("15,38", "15,26")
FUTURE = ROW.replace("18.12.2026", "21.12.2026").replace("15,38", "15,09")


def load(html, as_of=AS_OF):
    transport = Mock()
    transport.request.return_value = HttpResponse(200, html.encode("utf-8"))
    return fetch_curve(as_of=as_of, transport=transport)


class OfzCurveTests(unittest.TestCase):
    def test_find_official_table_and_latest_eligible_day(self):
        body = "<table>" + FUTURE + "</table>" + TABLE.format(rows=OLDER + FUTURE + ROW)
        with patch("invest_agent.curve.UrllibTransport") as transport:
            request = transport.return_value.request
            request.return_value = HttpResponse(200, body.encode("utf-8"))
            curve = fetch_curve(as_of=AS_OF)
        request.assert_called_once_with(
            method="GET",
            url="https://www.cbr.ru/hd_base/zcyc_params/",
            headers={"Accept": "text/html"},
            timeout_seconds=20,
        )
        self.assertEqual(curve["source_url"], CBR_CURVE_URL)
        self.assertEqual(curve["date"], "2026-12-18")
        self.assertEqual(
            curve["rates"],
            {
                "0.25": "14.56",
                "0.5": "14.37",
                "0.75": "14.39",
                "1": "14.52",
                "2": "15.38",
                "3": "16.13",
                "5": "17.01",
                "7": "17.40",
                "10": "17.56",
                "15": "17.64",
                "20": "17.70",
                "30": "17.85",
            },
        )
        self.assertEqual(load(body, date(2026, 12, 17))["rates"]["2"], "15.26")

    def test_maximum_age_is_seven_calendar_days_and_no_future(self):
        html = TABLE.format(rows=ROW)
        self.assertEqual(load(html, date(2026, 12, 25))["date"], "2026-12-18")
        with self.assertRaises(ValueError):
            load(html, date(2026, 12, 26))
        with self.assertRaises(ValueError):
            load(TABLE.format(rows=FUTURE))

    def test_reject_swapped_duplicate_or_missing_tenors_and_ambiguous_dates(self):
        html = TABLE.format(rows=ROW)
        for bad in (
            html.replace("<th>0,25</th>", ""),
            html.replace("<th>1</th>", "<th>2</th>"),
            html.replace("<th>7</th><th>10</th>", "<th>10</th><th>7</th>"),
            html.replace("18.12.2026", "31.11.2026"),
            html.replace("18.12.2026", "2026-12-18"),
            html + html,
            TABLE.format(rows=ROW + ROW),
            "<html></html>",
        ):
            with self.subTest(bad=bad[:100]), self.assertRaises(ValueError):
                load(bad)

    def test_never_fill_incomplete_latest_row_from_old_data(self):
        for replacement in (
            "",
            "<td></td>",
            "<td>1</td><td>2</td>",
            "<td>101 bp</td>",
            "<td>1e2</td>",
            "<td>NaN</td>",
            "<td>-100,00</td>",
        ):
            bad = ROW.replace("<td>15,38</td>", replacement)
            with self.subTest(replacement=replacement), self.assertRaises(ValueError):
                load(TABLE.format(rows=bad + OLDER))

    def test_no_retry_or_fabricated_rates_on_errors(self):
        for response in (HttpResponse(503, b"down"), HttpResponse(200, b"\xff"), TimeoutError()):
            transport = Mock()
            transport.request.side_effect = [response]
            with self.subTest(response=response), self.assertRaises(ValueError):
                fetch_curve(as_of=AS_OF, transport=transport)
            transport.request.assert_called_once()

    def test_linear_interpolation_uses_numeric_tenors_and_rates_in_percent(self):
        curve = load(TABLE.format(rows=ROW))
        for term, expected in (
            ("0.25", "14.56"),
            ("0.375", "14.465"),
            ("2.5", "15.755"),
            ("7", "17.40"),
            ("8.5", "17.48"),
            ("30", "17.85"),
        ):
            self.assertEqual(rate_at(curve, Decimal(term)), Decimal(expected))
        for bad in ("0", "0.24", "-1", "30.1", "Infinity", "NaN"):
            with self.subTest(years=bad), self.assertRaises(ValueError):
                rate_at(curve, Decimal(bad))

    def test_malformed_offline_nodes(self):
        for rates in ({}, {"1": "NaN"}, {"0": "4"}, {"1": "2", "1.0": "3"}, {"x": "1"}):
            with self.subTest(rates=rates), self.assertRaises(ValueError):
                rate_at({"rates": rates}, Decimal("1"))
