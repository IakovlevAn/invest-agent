"""Bank of Russia OFZ zero yields in annual percent, as published.

Use annual compounding for the published spot yields. MOEX's parametric model
distinguishes these from its continuous G(t) in bp (methodology dated 2021-02-09,
https://fs.moex.com/files/14299/37691). Linear interpolation is an approximation.
The result is a reference yield, not an executable price for a coupon bond.
"""

from __future__ import annotations

import re
from datetime import date, datetime, timedelta
from decimal import Decimal
from html.parser import HTMLParser
from http.client import HTTPException

from .http import HttpTransport, UrllibTransport

CBR_CURVE_URL = "https://www.cbr.ru/hd_base/zcyc_params/"
_TENORS = ("0.25", "0.5", "0.75", "1", "2", "3", "5", "7", "10", "15", "20", "30")


class _Tables(HTMLParser):
    """Keep row and table boundaries so missing cells cannot shift later rates."""

    def __init__(self) -> None:
        super().__init__()
        self.tables: list[list[list[str]]] = []
        self.table: list[list[str]] | None = None
        self.row: list[str] | None = None
        self.cell: list[str] | None = None

    def handle_starttag(self, tag, attrs):
        if tag == "table":
            self.table = []
        elif tag == "tr" and self.table is not None:
            self.row = []
        elif tag in ("td", "th") and self.row is not None:
            self.cell = []

    def handle_data(self, data):
        if self.cell is not None:
            self.cell.append(data)

    def handle_endtag(self, tag):
        if tag in ("td", "th") and self.cell is not None and self.row is not None:
            self.row.append(" ".join("".join(self.cell).split()))
            self.cell = None
        elif tag == "tr" and self.row is not None and self.table is not None:
            self.table.append(self.row)
            self.row = None
        elif tag == "table" and self.table is not None:
            self.tables.append(self.table)
            self.table = self.row = self.cell = None


def _number(value: object) -> Decimal:
    text = str(value).strip().replace(",", ".")
    if not re.fullmatch(r"-?[0-9]{1,3}(?:\.[0-9]{1,6})?", text):
        raise ValueError("Invalid OFZ curve number")
    number = Decimal(text)
    if number <= -100:
        raise ValueError("Invalid annual effective rate")
    return number


def _parse(html: str, as_of: date) -> dict:
    parser = _Tables()
    parser.feed(html)
    parser.close()
    candidates = [
        rows
        for rows in parser.tables
        if rows
        and rows[0]
        and rows[0][0].casefold() == "дата"
        and len(rows[0]) > 1
        and rows[0][1].casefold() == "срок до погашения, лет"
    ]
    if len(candidates) != 1 or len(candidates[0]) < 3:
        raise ValueError("Expected one Bank of Russia zero yield table")
    _, header, *rows = candidates[0]
    if [_number(x) for x in header] != list(map(Decimal, _TENORS)):
        raise ValueError("Unexpected OFZ curve tenors")
    by_day: dict[date, list[str]] = {}
    for row in rows:
        if not row or not re.fullmatch(r"[0-9]{2}\.[0-9]{2}\.[0-9]{4}", row[0]):
            raise ValueError("Invalid OFZ curve date")
        observed = datetime.strptime(row[0], "%d.%m.%Y").date()
        if observed > as_of:
            continue
        if observed in by_day:
            raise ValueError("Duplicate OFZ curve date")
        by_day[observed] = row[1:]
    if not by_day:
        raise ValueError("No OFZ curve on or before the requested date")
    latest = max(by_day)
    if as_of - latest > timedelta(days=7):
        raise ValueError("Stale OFZ curve")
    # Never substitute an older row or blend dates when the latest row is incomplete.
    rates = {
        term: format(_number(value), "f")
        for term, value in zip(_TENORS, by_day[latest], strict=True)
    }
    return {"date": latest.isoformat(), "source_url": CBR_CURVE_URL, "rates": rates}


def fetch_curve(*, as_of: date, transport: HttpTransport | None = None) -> dict:
    """One read of the official recent window. No cache or fallback quotes."""
    if type(as_of) is not date:
        raise ValueError("An observation calendar date is required")
    try:
        response = (transport or UrllibTransport()).request(
            method="GET",
            url=CBR_CURVE_URL,
            headers={"Accept": "text/html"},
            timeout_seconds=20,
        )
    except (OSError, HTTPException) as exc:
        raise ValueError("Could not retrieve Bank of Russia zero yields") from exc
    if response.status != 200:
        raise ValueError(f"Bank of Russia zero yield request failed (HTTP {response.status})")
    return _parse(response.body.decode("utf-8"), as_of)


def rate_at(curve: dict, years: Decimal) -> Decimal:
    """Interpolate annual percent linearly in years, including both endpoints."""
    if not isinstance(years, Decimal) or not years.is_finite() or years <= 0:
        raise ValueError("Expected a positive finite Decimal tenor in years")
    rates = curve.get("rates") if isinstance(curve, dict) else None
    if not isinstance(rates, dict) or not rates:
        raise ValueError("Missing OFZ curve nodes")
    nodes = sorted((_number(t), _number(r)) for t, r in rates.items())
    if nodes[0][0] <= 0 or len({t for t, _ in nodes}) != len(nodes):
        raise ValueError("OFZ curve tenors must be positive and unique")
    previous = None
    for tenor, rate in nodes:
        if years == tenor:
            return rate
        if years < tenor:
            if previous is None:
                break
            left, low = previous
            return low + (rate - low) * (years - left) / (tenor - left)
        previous = tenor, rate
    raise ValueError("Cannot extrapolate OFZ curve")
