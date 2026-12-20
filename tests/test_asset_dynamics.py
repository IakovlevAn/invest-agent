from __future__ import annotations

import unittest
from dataclasses import replace
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal

from test_manager import bond, inputs, rating

from invest_agent.asset_dynamics import PortfolioAssetDynamicsAnalyzer
from invest_agent.credit import RatingBand
from invest_agent.domain import InstrumentType, PortfolioSnapshot, Position
from invest_agent.market.moex import MoexPriceHistory, MoexPricePoint

NOW = datetime(2026, 8, 8, 16, 0, tzinfo=UTC)


class FakeHistoryClient:
    def __init__(self, points: tuple[MoexPricePoint, ...] | None = None) -> None:
        self.points = points

    def fetch_price_history(
        self,
        secid: str,
        *,
        board_id: str,
        market: str,
        from_date: date,
    ) -> MoexPriceHistory:
        reference = Decimal("105") if market == "bonds" else Decimal("40")
        return MoexPriceHistory(
            secid=secid,
            board_id=board_id,
            market=market,
            points=self.points
            if self.points is not None
            else (
                MoexPricePoint(
                    trade_date=date(2026, 8, 1),
                    close_price=reference,
                    trades=10,
                    turnover_rub=Decimal("100000"),
                ),
            ),
            source_url=f"https://iss.moex.test/{secid}",
            fetched_at=NOW,
        )


class PortfolioAssetDynamicsAnalyzerTests(unittest.TestCase):
    def bond_history(self, points: tuple[MoexPricePoint, ...]) -> dict[str, object]:
        record = bond("RU000A000001", emitter_id=1, value="10000", yield_percent="20")
        _, bonds, _ = inputs(
            (record,),
            (rating(record.position.ticker, emitter_id=1, band=RatingBand.HIGH),),
        )
        snapshot = PortfolioSnapshot(
            account_ref="bcs:test",
            is_iis=True,
            as_of=NOW,
            cash_rub=Decimal("1000"),
            positions=(record.position,),
        )
        report = PortfolioAssetDynamicsAnalyzer(FakeHistoryClient(points)).analyze(snapshot, bonds)
        return report.as_dict()["assets"][0]

    def test_keeps_all_real_daily_observations_without_local_portfolio_snapshots(self) -> None:
        days = (92, 90, 60, 30, 7, 6, 5, 4, 3, 2, 1, 0, -1)
        points = tuple(
            MoexPricePoint(
                trade_date=NOW.date() - timedelta(days=days_ago),
                close_price=Decimal("97.6"),
                trades=10,
                turnover_rub=Decimal("1000"),
                face_value=Decimal("1000"),
                accrued_interest_rub=Decimal("4.81"),
                price_source_field="CLOSE",
            )
            for days_ago in reversed(days)
        )
        asset = self.bond_history(points)
        rows = asset["history"]
        self.assertEqual(len(rows), 11)
        self.assertEqual(rows[0]["trade_date"], "2026-05-10")
        self.assertEqual(rows[-1]["trade_date"], "2026-08-08")
        self.assertEqual(rows[-1]["fixed_quantity_clean_value_rub"], "9760.0")
        self.assertEqual(rows[-1]["fixed_quantity_dirty_value_rub"], "9808.10")
        self.assertEqual(rows[-1]["price_source_field"], "CLOSE")
        self.assertEqual(asset["history_basis"], "CURRENT_QUANTITY_RECONSTRUCTION")
        self.assertEqual(asset["history_fetched_at"], NOW.isoformat())
        self.assertEqual(asset["history_start_date"], "2026-05-10")

    def test_historical_face_controls_bond_value_across_amortization(self) -> None:
        points = tuple(
            MoexPricePoint(
                trade_date=day,
                close_price=Decimal("100"),
                trades=10,
                turnover_rub=None,
                face_value=face,
                accrued_interest_rub=Decimal("0"),
            )
            for day, face in (
                (date(2026, 8, 1), Decimal("1000")),
                (date(2026, 8, 2), Decimal("800")),
            )
        )
        rows = self.bond_history(points)["history"]
        self.assertEqual([row["fixed_quantity_clean_value_rub"] for row in rows], ["10000", "8000"])
        self.assertEqual([row["fixed_quantity_dirty_value_rub"] for row in rows], ["10000", "8000"])

    def test_missing_face_or_accrued_interest_stays_missing_without_today_face_fallback(
        self,
    ) -> None:
        points = (
            MoexPricePoint(date(2026, 8, 1), Decimal("100"), 10, None),
            MoexPricePoint(
                date(2026, 8, 2),
                Decimal("100"),
                10,
                None,
                face_value=Decimal("800"),
            ),
        )
        rows = self.bond_history(points)["history"]
        self.assertEqual(rows[0]["close_price"], "100")
        self.assertIsNone(rows[0]["face_value"])
        self.assertIsNone(rows[0]["fixed_quantity_clean_value_rub"])
        self.assertIsNone(rows[0]["fixed_quantity_dirty_value_rub"])
        self.assertEqual(rows[1]["fixed_quantity_clean_value_rub"], "8000")
        self.assertIsNone(rows[1]["accrued_interest_rub"])
        self.assertIsNone(rows[1]["fixed_quantity_dirty_value_rub"])

    def test_reports_each_supported_asset_and_keeps_unsupported_explicit(self) -> None:
        bond_record = bond(
            "RU000A000001",
            emitter_id=1,
            value="10000",
            yield_percent="20",
        )
        _, bonds, _ = inputs(
            (bond_record,),
            (rating("RU000A000001", emitter_id=1, band=RatingBand.HIGH),),
        )
        stock = Position(
            instrument_uid="BCS:TQBR:TEST",
            ticker="TEST",
            class_code="TQBR",
            instrument_type=InstrumentType.STOCK,
            quantity=Decimal("10"),
            market_price=Decimal("50"),
            market_value_rub=Decimal("500"),
            tradable=True,
        )
        foreign = Position(
            instrument_uid="BCS:OTC:LOCKED",
            ticker="LOCKED",
            class_code="OTC",
            instrument_type=InstrumentType.FOREIGN_STOCK,
            quantity=Decimal("1"),
            market_price=Decimal("100"),
            market_value_rub=Decimal("100"),
            tradable=False,
            blocked_reason="hold-only",
        )
        blocked = replace(
            stock,
            instrument_uid="BCS:TQBR:FROZEN",
            ticker="FROZEN",
            market_price=Decimal("10"),
            market_value_rub=Decimal("100"),
            tradable=False,
            blocked_reason="frozen by broker",
        )
        snapshot = PortfolioSnapshot(
            account_ref="bcs:test",
            is_iis=True,
            as_of=NOW,
            cash_rub=Decimal("2000"),
            positions=(bond_record.position, stock, foreign, blocked),
        )

        report = PortfolioAssetDynamicsAnalyzer(FakeHistoryClient()).analyze(
            snapshot,
            bonds,
        )
        payload = report.as_dict()

        self.assertEqual(len(payload["assets"]), 4)
        by_ticker = {item["ticker"]: item for item in payload["assets"]}
        self.assertTrue(by_ticker["TEST"]["tradable"])
        self.assertFalse(by_ticker["LOCKED"]["tradable"])
        self.assertFalse(by_ticker["FROZEN"]["tradable"])
        self.assertEqual(by_ticker["FROZEN"]["market_value_rub"], "100")
        self.assertTrue(by_ticker["FROZEN"]["history"])
        self.assertEqual(by_ticker["FROZEN"]["changes"], {})
        self.assertEqual(by_ticker["FROZEN"]["signal"], "UNAVAILABLE")
        self.assertEqual([item["ticker"] for item in payload["alerts"]], ["RU000A000001"])
        self.assertEqual(by_ticker["RU000A000001"]["signal"], "REVIEW")
        self.assertEqual(by_ticker["TEST"]["signal"], "NO_MATERIAL_DECLINE")
        self.assertEqual(by_ticker["LOCKED"]["signal"], "UNAVAILABLE")
        self.assertEqual(by_ticker["TEST"]["history"][0]["fixed_quantity_clean_value_rub"], "400")
        self.assertIsNone(by_ticker["TEST"]["history"][0]["fixed_quantity_dirty_value_rub"])
        self.assertEqual(by_ticker["LOCKED"]["history"], [])


if __name__ == "__main__":
    unittest.main()
