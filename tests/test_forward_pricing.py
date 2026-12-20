import json
import unittest
from dataclasses import asdict, replace
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal

from test_moex import fixture

from invest_agent.forward_pricing import price_lot
from invest_agent.market.moex import (
    MoexBondAmortization,
    MoexBondCoupon,
    MoexBondOffer,
    MoexBondSchedule,
)

D = Decimal
TODAY = date(2026, 1, 1)
FIRST = TODAY + timedelta(days=365)
LAST = FIRST + timedelta(days=365)
SCHEDULE = MoexBondSchedule(
    secid="DEMO",
    isin="RU000A000001",
    source_url="https://example.test/",
    fetched_at=datetime(2026, 1, 1, tzinfo=UTC),
    coupons=(
        MoexBondCoupon(FIRST, None, TODAY, D(1000), "RUB", D(100), D(10), D(100)),
        MoexBondCoupon(LAST, None, FIRST, D(600), "RUB", D(60), D(10), D(60)),
    ),
    amortizations=(
        MoexBondAmortization(FIRST, D(1000), D(1000), "RUB", D(40), D(400), D(400), "amort"),
        MoexBondAmortization(LAST, D(600), D(1000), "RUB", D(60), D(600), D(600), "maturity"),
    ),
    offers=(),
)


def price(schedule=SCHEDULE, **changes):
    kwargs = dict(
        as_of=TODAY,
        ask=D(2000),
        bid=D(1980),
        units=2,
        face=D(1000),
        horizon_days=365,
        fee_rate=D("0.001"),
        reinvest_percent=D(5),
        shifts={"lower": D(-5), "base": D(0), "higher": D(5)},
    )
    return price_lot(schedule, **{**kwargs, **changes})


class ForwardPricingTests(unittest.TestCase):
    def test_amortization_residual_spread_and_fees(self):
        result = price()
        self.assertAlmostEqual(result["yield_percent"], D(10), places=20)
        self.assertEqual(result["maturity"], LAST.isoformat())
        self.assertEqual(result["entry_rub"], D(2002))
        self.assertEqual(result["coupon_rub"], D(200))
        self.assertEqual(result["principal_rub"], D(800))
        self.assertEqual(result["reinvestment_rub"], 0)
        # 60% of the original face remains. The lot spread falls from 20 to 12.
        for scenario, factor in (("lower", "1.05"), ("base", "1.1"), ("higher", "1.15")):
            exit_bid = D(1320) / D(factor) - 12
            expected = 1000 + exit_bid * D("0.999") - 2002
            self.assertAlmostEqual(result["exit_bid_rub"][scenario], exit_bid, places=20)
            self.assertAlmostEqual(result["pnl_rub"][scenario], expected, places=20)

    def test_principal_and_coupon_reinvested_without_exit_fee_at_maturity(self):
        result = price(horizon_days=730)
        self.assertEqual(result["coupon_rub"], D(320))
        self.assertEqual(result["principal_rub"], D(2000))
        self.assertEqual(result["reinvestment_rub"], D(50))
        self.assertEqual(set(result["exit_bid_rub"].values()), {D(0)})
        self.assertEqual(set(result["pnl_rub"].values()), {D(368)})
        later = price(horizon_days=1095)
        self.assertEqual(later["pnl_rub"]["base"], D(2370) * D("1.05") - D(2002))

    def test_immediate_sale_pays_spread_once_and_both_fees(self):
        result = price(horizon_days=0)
        self.assertAlmostEqual(result["pnl_rub"]["base"], D("-23.98"), places=20)

    def test_effective_yield_from_dirty_price_and_actual_days(self):
        # One remaining payment of 660 per security in 180 days.
        result = price(
            as_of=LAST - timedelta(days=180),
            ask=D(1200),
            bid=D(1198),
            face=D(600),
            horizon_days=90,
            fee_rate=D(0),
        )
        self.assertAlmostEqual(
            result["yield_percent"],
            (D("1.1") ** (D(365) / 180) - 1) * 100,
            places=19,
        )
        self.assertEqual(result["coupon_rub"], 0)
        self.assertEqual(result["principal_rub"], 0)
        self.assertAlmostEqual(
            result["pnl_rub"]["base"],
            1320 / D("1.1").sqrt() - 2 - 1200,
            places=20,
        )

    def test_negative_yield_and_no_double_count_on_purchase_date(self):
        result = price(as_of=FIRST, ask=D(1500), bid=D(1499), face=D(600))
        self.assertAlmostEqual(result["yield_percent"], D("-12"), places=20)
        self.assertEqual(result["principal_rub"], D(1200))
        self.assertEqual(result["coupon_rub"], D(120))

    def test_json_round_trip_and_complete_iss_table(self):
        archived = json.loads(json.dumps(asdict(SCHEDULE), default=str))
        self.assertEqual(price(archived), price())
        raw = fixture("moex_bondization_0.json")
        with self.assertRaisesRegex(ValueError, "incomplete_schedule"):
            price(raw)
        raw["coupons.cursor"]["data"] = []
        with self.assertRaisesRegex(ValueError, "incomplete_schedule"):
            price(raw)
        raw["offers"]["data"] = []
        raw["coupons.cursor"]["data"] = [[0, 1, 20]]
        raw["coupons"]["data"] = [raw["coupons"]["data"][0]]
        raw["amortizations"]["data"][0][3] = "2026-09-01"
        result = price(raw, as_of=date(2026, 8, 8))
        self.assertEqual(result["coupon_rub"], D("33.28"))
        self.assertEqual(result["principal_rub"], D(2000))
        raw["amortizations"]["data"][0][0] = "OTHER"
        with self.assertRaisesRegex(ValueError, "schedule"):
            price(raw, as_of=date(2026, 8, 8))

    def test_past_offer_is_not_a_future_exit(self):
        offer = MoexBondOffer(TODAY, None, None, D(1000), "RUB", D(100), None, None, "put")
        for offered in (None, TODAY, FIRST, LAST):
            with self.subTest(offered=offered), self.assertRaisesRegex(ValueError, "offer"):
                price(replace(SCHEDULE, offers=(replace(offer, offer_date=offered),)))
        past = replace(offer, offer_date=TODAY - timedelta(days=1))
        self.assertEqual(price(replace(SCHEDULE, offers=(past,))), price())

    def test_constant_reported_face_is_cross_checked_against_both_payment_bases(self):
        first, second = TODAY + timedelta(days=91), TODAY + timedelta(days=182)
        # A previous payment reduced 1,000 to 700. ISS repeats 700 in all rows.
        # Redemption percentages refer to 1,000, coupons to 700 and then 500.
        a = MoexBondCoupon(first, None, TODAY, D(700), "RUB", D("26.35"), D("15.1"), None)
        b = replace(a, start_date=first, coupon_date=second, value=D("18.82"))
        x = MoexBondAmortization(first, D(700), D(1000), "RUB", D(20), D(200), None, "amort")
        y = replace(x, amortization_date=second, value_percent=D(50), value=D(500))
        schedule = replace(SCHEDULE, coupons=(a, b), amortizations=(x, y))
        kwargs = dict(face=D(700), units=1, ask=D(701), bid=D(700), horizon_days=182)
        result = price(schedule, **kwargs)
        self.assertEqual(result["coupon_rub"], D("45.17"))
        self.assertEqual(result["principal_rub"], D(700))
        for change in (
            {"coupons": (a, replace(b, value=D("26.35")))},
            {"amortizations": (x, replace(y, value_percent=D(70)))},
            {"amortizations": (x, replace(y, initial_face_value=D(2000), value_percent=D(25)))},
            {"amortizations": (x, replace(y, initial_face_value=None))},
            {"amortizations": (x, replace(y, value=None))},
        ):
            with self.subTest(change=change), self.assertRaises(ValueError):
                price(replace(schedule, **change), **kwargs)

    def test_constant_face_and_no_past_amortization_match_declining_schedule(self):
        first, last = SCHEDULE.coupons
        x, y = SCHEDULE.amortizations
        schedule = replace(
            SCHEDULE,
            coupons=(first, replace(last, face_value=D(1000))),
            amortizations=(x, replace(y, face_value=D(1000))),
        )
        self.assertEqual(price(schedule), price())

    def test_no_invented_principal_coupons_or_ex_coupon_price(self):
        a, b = SCHEDULE.coupons
        x, y = SCHEDULE.amortizations
        for change in (
            {"amortizations": ()},
            {"amortizations": (x, y, y)},
            {"amortizations": (x, replace(y, value=D(590), value_rub=D(590)))},
            {"amortizations": (x, replace(y, value=None, value_rub=None))},
            {"amortizations": (x, replace(y, currency="USD"))},
            {"coupons": ()},
            {"coupons": (a,)},
            {"coupons": (b,)},
            {"coupons": (a, a, b)},
            {"coupons": (a, replace(b, value=None, value_rub=None))},
            {"coupons": (a, replace(b, annual_percent=None))},
            {"coupons": (a, replace(b, annual_percent=D(11)))},
            {"coupons": (a, replace(b, start_date=FIRST + timedelta(days=1)))},
            {"coupons": (a, replace(b, value=D(45)))},
            {"coupons": (a, replace(b, face_value=D(900)))},
            {"coupons": (a, replace(b, record_date=FIRST))},
            {"coupons": (replace(a, record_date=TODAY), b)},
        ):
            with self.subTest(change=change), self.assertRaises(ValueError):
                price(replace(SCHEDULE, **change))

    def test_rejects_bad_price_or_assumptions(self):
        for change in (
            {"units": True},
            {"units": 0},
            {"horizon_days": -1},
            {"face": None},
            {"face": D(999)},
            {"bid": D(2100)},
            {"bid": D(0)},
            {"ask": D("NaN")},
            {"fee_rate": D(1)},
            {"reinvest_percent": D(-100)},
            {"shifts": {}},
            {"shifts": {"bad": D(-125)}},
            {"shifts": {"bad": D("Infinity")}},
        ):
            with self.subTest(change=change), self.assertRaises(ValueError):
                price(**change)
