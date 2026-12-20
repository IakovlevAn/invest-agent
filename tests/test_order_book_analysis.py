from __future__ import annotations

import unittest
from datetime import UTC, datetime
from decimal import Decimal

from invest_agent.brokers.bcs import BcsOrderBook, BcsOrderBookLevel
from invest_agent.domain import Side
from invest_agent.order_book_analysis import summarize_order_book


class OrderBookAnalysisTests(unittest.TestCase):
    def test_buy_depth_reports_partial_visible_fill_and_spread(self) -> None:
        book = BcsOrderBook(
            ticker="TEST",
            class_code="TQCB",
            observed_at=datetime(2026, 9, 7, tzinfo=UTC),
            bids=(BcsOrderBookLevel(Decimal("99.90"), 20),),
            asks=(
                BcsOrderBookLevel(Decimal("100.10"), 3),
                BcsOrderBookLevel(Decimal("100.20"), 4),
                BcsOrderBookLevel(Decimal("100.30"), 10),
            ),
        )

        result = summarize_order_book(
            book,
            side=Side.BUY,
            limit_price=Decimal("100.20"),
            requested_units=10,
        )

        self.assertEqual(result["liquidity_state"], "PARTIALLY_VISIBLE_AT_LIMIT")
        self.assertEqual(result["visible_units_at_limit"], 7)
        self.assertEqual(result["visible_fill_units"], 7)
        self.assertEqual(result["visible_unfilled_units"], 3)
        self.assertEqual(result["visible_fill_share_percent"], "70.0")
        self.assertEqual(result["visible_worst_fill_price"], "100.20")
        self.assertEqual(result["top_levels"][1]["cumulative_quantity_units"], 7)
        self.assertFalse(result["top_levels"][2]["within_limit"])

    def test_sell_depth_uses_descending_bids(self) -> None:
        book = BcsOrderBook(
            ticker="TEST",
            class_code="TQCB",
            observed_at=datetime(2026, 9, 7, tzinfo=UTC),
            bids=(
                BcsOrderBookLevel(Decimal("99.80"), 7),
                BcsOrderBookLevel(Decimal("100.00"), 5),
            ),
            asks=(BcsOrderBookLevel(Decimal("100.10"), 10),),
        )

        result = summarize_order_book(
            book,
            side=Side.SELL,
            limit_price=Decimal("99.90"),
            requested_units=4,
        )

        self.assertEqual(result["liquidity_state"], "FULLY_VISIBLE_AT_LIMIT")
        self.assertEqual(result["visible_units_at_limit"], 5)
        self.assertEqual(result["visible_fill_units"], 4)
        self.assertEqual(result["visible_weighted_average_price"], "100.00")


if __name__ == "__main__":
    unittest.main()
