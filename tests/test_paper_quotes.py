import unittest
from dataclasses import replace
from datetime import timedelta
from decimal import Decimal
from types import SimpleNamespace
from unittest.mock import Mock, patch

from test_manager import bond
from test_trade_proposal import (
    ISIN,
    NOW,
    POLICY_PATH,
    MultiFakeBcsClient,
    basket_report_and_snapshot,
    new_candidate,
)

from invest_agent.broker_checks import _build_check
from invest_agent.domain import Side
from invest_agent.manager import ManagerPolicy
from invest_agent.opportunities import review_opportunities
from invest_agent.paper_quotes import enrich_quotes, exit_quotes

OTHER = "RU000A000003"


class PaperQuoteTests(unittest.TestCase):
    def setUp(self):
        source = MultiFakeBcsClient()
        self.instrument = replace(source.instrument, lot_size=2)
        (quote,) = source.fetch_quotes(None, ((ISIN, "TQCB"),))
        self.quote = replace(quote, received_at=NOW)
        book = source.fetch_order_book(None, ticker=ISIN, class_code="TQCB")
        self.book = replace(
            book,
            received_at=NOW,
            bids=(replace(book.bids[0], quantity=11),),
            asks=(replace(book.asks[0], quantity=7),),
        )
        self.client = Mock(spec=["fetch_order_book", "fetch_quotes", "fetch_instruments_by_isins"])
        self.client.fetch_order_book.return_value = self.book
        self.client.fetch_instruments_by_isins.return_value = (self.instrument,)
        self.client.fetch_quotes.return_value = (self.quote,)
        self.check = _build_check(
            isin=ISIN,
            recommendation_ticker=ISIN,
            side=Side.BUY,
            target_amount_rub=Decimal(0),
            instrument=self.instrument,
            quotes={(ISIN, "TQCB"): self.quote},
        )
        self.row = {
            "isin": ISIN,
            "units": 2,
            "dirty_lot_rub": "2022",
            "standalone_capacity": {"max_units": 10, "dirty_rub": "10110"},
        }
        self.review = {"new_issue_comparisons": [self.row]}
        self.bonds = SimpleNamespace(positions=())

    def read(self, *checks):
        return enrich_quotes(
            self.review,
            checks,
            self.bonds,
            self.client,
            None,
            now=NOW,
            max_age=60,
        )

    def exits(self, *isins):
        return exit_quotes(isins, self.client, None, now=NOW, max_age=60)

    def test_depth_caps_independent_capacity_in_whole_lots_with_accrual(self):
        result = self.read(self.check)[ISIN]
        self.client.fetch_order_book.assert_called_once_with(
            None,
            ticker=ISIN,
            class_code="TQCB",
            depth=1,
        )
        self.assertEqual(len(self.client.mock_calls), 1)
        self.assertEqual(result["status"], "ok")
        self.assertEqual(Decimal(result["face_rub"]), 1000)
        self.assertEqual(Decimal(result["accrued_rub"]), 10)
        self.assertEqual(Decimal(result["bid_lot_rub"]), 2018)
        self.assertEqual(Decimal(result["ask_lot_rub"]), 2022)
        self.assertEqual(result["lot_units"], 2)
        self.assertEqual(result["bid_lots"], 5)
        self.assertEqual(result["ask_lots"], 3)
        self.assertEqual(result["max_buy_lots"], 3)
        self.row["standalone_capacity"] = {"max_units": 4, "dirty_rub": "4044"}
        self.assertEqual(self.read(self.check)[ISIN]["max_buy_lots"], 2)

    def test_held_issue_requires_the_matching_tradable_holding(self):
        self.review = {"held_issue_comparisons": [self.row]}
        self.assertEqual(self.read(self.check)[ISIN]["status"], "unavailable")
        self.client.fetch_order_book.assert_not_called()
        self.bonds.positions = (bond(ISIN, emitter_id=2, value="10000", yield_percent="18"),)
        self.assertEqual(self.read(self.check)[ISIN]["status"], "ok")

    def test_accepts_the_manager_review_without_changing_its_standalone_capacity(self):
        policy, base, _ = basket_report_and_snapshot()
        candidate = new_candidate(amount="0")
        report = replace(base, new_bond_candidates=(candidate,), data_failures=())
        check = replace(
            self.check,
            isin=candidate.isin,
            recommendation_ticker=candidate.ticker,
            bcs_ticker=candidate.ticker,
        )
        self.client.fetch_order_book.return_value = replace(self.book, ticker=candidate.ticker)
        self.review = review_opportunities(
            report,
            (check,),
            {"T1": Decimal(50000)},
            policy,
            ManagerPolicy.from_toml(POLICY_PATH),
            now=NOW,
            max_age=60,
        )
        (row,) = self.review["new_issue_comparisons"]
        capacity = row["standalone_capacity"].copy()
        self.assertGreater(capacity["max_units"], 6)
        self.assertEqual(self.read(check)[candidate.isin]["max_buy_lots"], 3)
        self.assertEqual(row["standalone_capacity"], capacity)

    def test_no_read_without_one_eligible_check_and_consistent_costs(self):
        self.assertEqual(self.read()[ISIN]["status"], "unavailable")
        self.assertEqual(self.read(self.check, self.check)[ISIN]["status"], "unavailable")
        for change in (
            {"side": Side.SELL},
            {"isin": OTHER},
            {"bcs_ticker": OTHER},
            {"trading_status": 2},
            {"trading_is_open": False},
            {"blockers": ("closed",)},
            {"broker_catalog_available": False},
            {"instrument_blocked": True},
            {"available_for_unqualified": False},
            {"lot_size": 0},
            {"face_value": None},
            {"accrued_interest": Decimal("-1")},
            {"offer": self.check.bid},
            {"bid": Decimal(101)},
            {"bid": None},
            {"minimum_price_step": Decimal(0)},
            {"offer": Decimal("99.999")},
            {"offer": Decimal("NaN")},
            {"quote_received_at": None},
            {"quote_observed_at": NOW.replace(tzinfo=None).isoformat()},
            {"quote_observed_at": (NOW - timedelta(days=1)).isoformat()},
            {"quote_received_at": (NOW - timedelta(seconds=61)).isoformat()},
            {"quote_observed_at": (NOW + timedelta(seconds=8)).isoformat()},
        ):
            with self.subTest(change=change):
                result = self.read(replace(self.check, **change))[ISIN]
                self.assertEqual(result["status"], "unavailable")
                self.assertIsNone(result["bid_lot_rub"])
        self.row["dirty_lot_rub"] = "999"
        self.assertEqual(self.read(self.check)[ISIN]["status"], "unavailable")
        del self.row["standalone_capacity"]
        self.assertEqual(self.read(self.check), {})
        self.assertFalse(self.client.mock_calls)

    def test_invalid_or_mismatched_book_never_gives_a_price(self):
        (ask,) = self.book.asks
        for change in (
            {"ticker": OTHER},
            {"class_code": "OTHER"},
            {"received_at": None},
            {"received_at": NOW - timedelta(seconds=61)},
            {"received_at": NOW + timedelta(seconds=7)},
            {"observed_at": NOW + timedelta(days=1)},
            {"observed_at": NOW - timedelta(days=1)},
            {"bids": ()},
            {"asks": ()},
            {"asks": (ask, ask)},
            {"asks": (replace(ask, quantity=True),)},
            {"asks": (replace(ask, quantity=1),)},
            {"asks": (replace(ask, price=Decimal(101)),)},
            {"bids": self.book.asks},
        ):
            with self.subTest(change=change):
                self.client.fetch_order_book.return_value = replace(self.book, **change)
                result = self.read(self.check)[ISIN]
                self.assertEqual(result["status"], "unavailable")
                self.assertIsNone(result["ask_lots"])

    def test_old_event_on_the_same_day_is_allowed_with_a_fresh_receipt(self):
        earlier = NOW - timedelta(hours=2)
        self.client.fetch_order_book.return_value = replace(self.book, observed_at=earlier)
        check = replace(self.check, quote_observed_at=earlier.isoformat())
        self.assertEqual(self.read(check)[ISIN]["status"], "ok")

    def test_elapsed_request_time_is_counted_and_rechecked(self):
        for seconds, status in ((8, "ok"), (61, "unavailable")):
            later = NOW + timedelta(seconds=seconds)
            self.client.fetch_order_book.return_value = replace(self.book, received_at=later)
            with patch("invest_agent.paper_quotes.monotonic", side_effect=[0, 0, seconds, seconds]):
                self.assertEqual(self.read(self.check)[ISIN]["status"], status)

    def test_book_limit_and_read_error_do_not_hide_other_results(self):
        isins = [f"RU000A{i:06d}" for i in range(13)]
        checks = [replace(self.check, isin=i, recommendation_ticker=i, bcs_ticker=i) for i in isins]
        self.review["new_issue_comparisons"] = [dict(self.row, isin=i) for i in isins]
        self.client.fetch_order_book.side_effect = [
            RuntimeError("private message"),
            *(replace(self.book, ticker=i) for i in isins[1:]),
        ]
        result = self.read(*checks)
        self.assertEqual(self.client.fetch_order_book.call_count, 10)
        self.assertNotIn("private message", str(result))
        self.assertEqual(result[isins[0]]["status"], "unavailable")
        self.assertEqual(result[isins[1]]["status"], "ok")
        self.assertEqual(result[isins[-1]]["status"], "unavailable")

    def test_exit_quotes_only_read_selected_instruments_and_never_grant_buy_capacity(self):
        self.assertEqual(self.exits(), {})
        self.assertEqual(self.exits(None, "BAD", "RU000A00000!"), {})
        self.assertFalse(self.client.mock_calls)
        self.client.fetch_instruments_by_isins.return_value = (
            replace(self.instrument, available_for_unqualified=False),
        )
        result = self.exits(ISIN, ISIN, OTHER, "RU000A000004")
        self.client.fetch_instruments_by_isins.assert_called_once_with(None, (ISIN, OTHER))
        self.client.fetch_quotes.assert_called_once_with(None, ((ISIN, "TQCB"),))
        self.assertEqual(result[ISIN]["status"], "ok")
        self.assertIsNone(result[ISIN]["max_buy_lots"])
        self.assertEqual(result[ISIN]["bid_lots"], 5)
        self.assertEqual(result[OTHER]["status"], "unavailable")
        self.assertEqual(len(self.client.mock_calls), 3)

    def test_exit_rejects_missing_ambiguous_stale_or_closed_quotes_before_book(self):
        for quotes in (
            (),
            (self.quote, self.quote),
            (replace(self.quote, ticker=OTHER),),
            (replace(self.quote, class_code="OTHER"),),
            (replace(self.quote, currency="USD"),),
            (replace(self.quote, security_trading_status=2),),
            (replace(self.quote, received_at=NOW - timedelta(seconds=65)),),
        ):
            self.client.fetch_quotes.return_value = quotes
            self.assertEqual(self.exits(ISIN)[ISIN]["status"], "unavailable")
        self.client.fetch_instruments_by_isins.side_effect = RuntimeError("private message")
        result = self.exits(ISIN)
        self.assertEqual(result[ISIN]["status"], "unavailable")
        self.assertNotIn("private message", str(result))
        self.client.fetch_order_book.assert_not_called()
