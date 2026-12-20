from __future__ import annotations

import json
import unittest
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal

from invest_agent.bond_report import BondMarketReport, EnrichedBondPosition
from invest_agent.credit import (
    CreditAnalysisPolicy,
    CreditPortfolioAnalyzer,
    RatingBand,
    normalize_rating_band,
    render_credit_report_json,
)
from invest_agent.domain import InstrumentType, Position
from invest_agent.market.moex import MoexBondFacts, MoexBondSnapshot, MoexEmitter
from invest_agent.ratings.cbr import CbrRatingAction, CbrRatingsApiError

NOW = datetime(2026, 8, 8, 14, 40, tzinfo=UTC)


def action(
    *,
    object_id: str = "issuer",
    inn: str = "1234567890",
    isin: str | None = None,
    value: str = "BBB+(RU)",
    outlook: str = "Стабильный",
    released: date = date(2026, 4, 1),
    rating_action: str = "Рейтинг подтвержден",
    agency: str = "АКРА (АО)",
) -> CbrRatingAction:
    return CbrRatingAction(
        object_id=object_id,
        object_name="Эмитент",
        subject_name=None,
        object_type="BNFC" if isin is None else "BND",
        inn=inn,
        isin=isin,
        rating_value=value,
        outlook=outlook,
        agency=agency,
        release_date=released,
        rating_action=rating_action,
        release_url="https://agency.example/release",
    )


def enriched_bond(
    ticker: str = "BOND1",
    *,
    isin: str = "RU000A123456",
    value: str = "100000",
    emitter_id: int = 1,
    has_default: bool = False,
    has_technical_default: bool = False,
) -> EnrichedBondPosition:
    position = Position(
        instrument_uid=f"BCS:TQCB:{ticker}",
        ticker=ticker,
        class_code="TQCB",
        instrument_type=InstrumentType.BOND,
        quantity=Decimal("100"),
        market_price=Decimal("1000"),
        market_value_rub=Decimal(value),
        tradable=True,
    )
    facts = MoexBondFacts(
        secid=ticker,
        isin=isin,
        name=ticker,
        short_name=ticker,
        primary_board="TQCB",
        emitter_id=emitter_id,
        issue_name=ticker,
        registration_number=None,
        issue_date=date(2025, 1, 1),
        maturity_date=date(2028, 1, 1),
        face_value=Decimal("1000"),
        face_currency="SUR",
        issue_size=Decimal("1000000"),
        list_level=2,
        coupon_percent=Decimal("20"),
        coupon_value=Decimal("16"),
        coupon_frequency=12,
        coupon_benchmark=None,
        coupon_benchmark_spread=None,
        next_coupon_date=date(2026, 9, 1),
        offer_date=None,
        bond_type="Фикс",
        bond_subtype="До погашения",
        qualified_only=False,
        has_default=has_default,
        has_technical_default=has_technical_default,
        source_url=f"https://iss.moex.com/{ticker}",
    )
    emitter = MoexEmitter(
        emitter_id=emitter_id,
        title="ООО Эмитент",
        short_title="ООО Эмитент",
        inn="1234567890",
        ogrn=None,
        website=None,
        source_url=f"https://iss.moex.com/emitters/{emitter_id}",
    )
    return EnrichedBondPosition(
        position=position,
        moex=MoexBondSnapshot(facts=facts, market=None, fetched_at=NOW),
        emitter=emitter,
        missing_fields=(),
    )


def market_report(*records: EnrichedBondPosition) -> BondMarketReport:
    value = sum((record.position.market_value_rub for record in records), Decimal("0"))
    return BondMarketReport(
        account_ref="bcs:test",
        portfolio_as_of=NOW,
        fetched_at=NOW,
        total_portfolio_value_rub=value,
        total_bond_positions=len(records),
        bond_value_rub=value,
        covered_bond_value_rub=value,
        market_covered_bond_value_rub=Decimal("0"),
        issuer_covered_value_rub=value,
        positions=records,
        issuer_exposures=(),
        failures=(),
        issuer_hhi_on_covered_bonds=Decimal("1"),
        effective_issuer_count=Decimal("1"),
    )


class FakeRatingsClient:
    def __init__(
        self,
        *,
        issuer: tuple[CbrRatingAction, ...] = (),
        issues: dict[str, tuple[CbrRatingAction, ...]] | None = None,
        fail: bool = False,
    ) -> None:
        self.issuer = issuer
        self.issues = issues or {}
        self.fail = fail
        self.inn_calls: list[str] = []

    def fetch_by_inn(self, inn: str) -> tuple[CbrRatingAction, ...]:
        self.inn_calls.append(inn)
        if self.fail:
            raise CbrRatingsApiError("searchRating", 503)
        return self.issuer

    def fetch_by_isin(self, isin: str) -> tuple[CbrRatingAction, ...]:
        if self.fail:
            raise CbrRatingsApiError("searchRating", 503)
        return self.issues.get(isin, ())


class CreditPortfolioTests(unittest.TestCase):
    def analyze(
        self,
        client: FakeRatingsClient,
        *records: EnrichedBondPosition,
        max_age: int = 400,
    ):
        return CreditPortfolioAnalyzer(
            client,
            CreditAnalysisPolicy(max_age),
            now=lambda: NOW,
        ).analyze(market_report(*records))

    def test_normalizes_agency_notations_only_to_broad_bands(self) -> None:
        self.assertEqual(normalize_rating_band("AAA(RU)"), RatingBand.HIGHEST)
        self.assertEqual(normalize_rating_band("ruAA-"), RatingBand.HIGH)
        self.assertEqual(normalize_rating_band("A+.ru"), RatingBand.STRONG)
        self.assertEqual(normalize_rating_band("BBB+|ru|"), RatingBand.ADEQUATE)
        self.assertEqual(normalize_rating_band("BB.ru"), RatingBand.SPECULATIVE)
        self.assertEqual(normalize_rating_band("D(RU)"), RatingBand.DEFAULT)
        self.assertEqual(normalize_rating_band("особая шкала"), RatingBand.UNRATED)

    def test_excludes_withdrawn_rating_of_an_unrelated_old_issue(self) -> None:
        current = action(outlook="DEV – развивающийся")
        old_issue = action(
            object_id="old",
            isin="RU000A654321",
            rating_action="Кредитный рейтинг отозван",
        )
        report = self.analyze(FakeRatingsClient(issuer=(current, old_issue)), enriched_bond())
        passport = report.passports[0]

        self.assertEqual(len(passport.ratings), 1)
        self.assertEqual(passport.ratings[0].scope, "ISSUER")
        self.assertEqual(passport.ratings[0].band, RatingBand.ADEQUATE)
        self.assertIn("RATING_WATCH", {signal.code for signal in passport.signals})
        self.assertNotIn("RATING_DOWNGRADE", {signal.code for signal in passport.signals})
        self.assertNotIn("RATING_WITHDRAWN", {signal.code for signal in passport.signals})

    def test_does_not_treat_previous_developing_outlook_as_current_watch(self) -> None:
        stabilized = action(
            outlook="STA – стабильный",
            rating_action="Прогноз изменен с развивающегося на стабильный",
        )
        report = self.analyze(FakeRatingsClient(issuer=(stabilized,)), enriched_bond())

        self.assertNotIn(
            "RATING_WATCH",
            {signal.code for signal in report.passports[0].signals},
        )

    def test_uncertain_current_outlook_blocks_clean_credit_classification(self) -> None:
        for outlook in ("Неопределённый", "UNW – неопределенный", "Uncertain", "Indeterminate"):
            with self.subTest(outlook=outlook):
                report = self.analyze(
                    FakeRatingsClient(issuer=(action(value="AA.ru", outlook=outlook),)),
                    enriched_bond(),
                )

                self.assertIn(
                    "RATING_WATCH",
                    {signal.code for signal in report.passports[0].signals},
                )

    def test_watch_status_does_not_require_the_word_placed(self) -> None:
        for outlook, rating_action in (
            ("Под наблюдением", "Рейтинг подтвержден"),
            ("CreditWatch", "Rating affirmed"),
            ("Стабильный", "Установлен статус «под наблюдением»"),
            ("Стабильный", "Сохранён статус «под наблюдением»"),
            ("STA – стабильный", "EWR – продление статуса «под наблюдением»"),
            ("Стабильный", "Кредитный рейтинг ruAA- находится под наблюдением"),
            ("Stable", "Rating remains under review"),
            ("Stable", "Rating is under observation"),
        ):
            with self.subTest(outlook=outlook, rating_action=rating_action):
                report = self.analyze(
                    FakeRatingsClient(
                        issuer=(action(outlook=outlook, rating_action=rating_action),)
                    ),
                    enriched_bond(),
                )

                self.assertIn(
                    "RATING_WATCH",
                    {signal.code for signal in report.passports[0].signals},
                )

    def test_cbr_nwr_status_on_exact_issue_blocks_new_purchases(self) -> None:
        isin = "RU000A10FZ16"
        current_issue = action(
            object_id="deloports-001p-05",
            isin=isin,
            value="ruAA-",
            outlook="NA – не предусмотрен методологией",
            released=date(2026, 8, 28),
            rating_action=(
                "NW – первичное присвоение кредитного рейтинга, "
                "NWR – присвоение статуса кредитного рейтинга «под наблюдением»"
            ),
            agency='АО "Эксперт РА"',
        )
        report = CreditPortfolioAnalyzer(
            FakeRatingsClient(issuer=(action(),), issues={isin: (current_issue,)}),
            CreditAnalysisPolicy(400),
            now=lambda: datetime(2026, 9, 5, 18, 0, tzinfo=UTC),
        ).analyze(market_report(enriched_bond(isin=isin)))

        signals = {signal.code: signal.severity.value for signal in report.passports[0].signals}
        self.assertEqual(signals["RATING_WATCH"], "WARNING")

    def test_resolved_watch_or_old_uncertain_outlook_is_not_current_risk(self) -> None:
        for rating_action in (
            "Снят статус «под наблюдением»",
            "Рейтинг выведен из статуса «под наблюдением»",
            "Rating removed from CreditWatch",
            "Прогноз изменен с неопределенного на стабильный",
        ):
            with self.subTest(rating_action=rating_action):
                report = self.analyze(
                    FakeRatingsClient(issuer=(action(rating_action=rating_action),)),
                    enriched_bond(),
                )

                self.assertNotIn(
                    "RATING_WATCH",
                    {signal.code for signal in report.passports[0].signals},
                )

    def test_old_watch_action_and_unrelated_issue_do_not_taint_current_issuer(self) -> None:
        report = self.analyze(
            FakeRatingsClient(
                issuer=(
                    action(outlook="Неопределенный", released=date(2026, 4, 1)),
                    action(outlook="Стабильный", released=date(2026, 5, 1)),
                    action(
                        object_id="old-issue",
                        isin="RU000A654321",
                        outlook="Под наблюдением",
                    ),
                )
            ),
            enriched_bond(),
        )

        self.assertEqual(len(report.passports[0].ratings), 1)
        self.assertNotIn(
            "RATING_WATCH",
            {signal.code for signal in report.passports[0].signals},
        )

    def test_reports_latest_downgrade_separately(self) -> None:
        downgraded = action(
            outlook="STA – стабильный",
            rating_action="Кредитный рейтинг понижен",
        )
        report = self.analyze(FakeRatingsClient(issuer=(downgraded,)), enriched_bond())

        self.assertIn(
            "RATING_DOWNGRADE",
            {signal.code for signal in report.passports[0].signals},
        )

    def test_prospective_downgrade_is_only_a_watch(self) -> None:
        for wording in (
            "Рейтинг на пересмотре с возможным понижением",
            "Установлен статус под наблюдением с возможностью понижения",
            "Прогноз понижен до негативного",
            "Rating under review for a possible downgrade",
            "Outlook downgraded",
        ):
            with self.subTest(wording=wording):
                client = FakeRatingsClient(issuer=(action(rating_action=wording),))
                passport = self.analyze(client, enriched_bond()).passports[0]
                self.assertEqual([s.code for s in passport.signals], ["RATING_WATCH"])

    def test_withdrawal_freshness_is_independent_of_other_agencies(self) -> None:
        stable = action(agency="B", released=NOW.date())
        for age in (1, 30, 31, 170):
            withdrawal = action(
                agency="A",
                rating_action="Рейтинг отозван",
                released=NOW.date() - timedelta(days=age),
            )
            for actions in ((withdrawal, stable), (stable, withdrawal)):
                with self.subTest(age=age, first=actions[0].agency):
                    client = FakeRatingsClient(issuer=actions)
                    passport = self.analyze(client, enriched_bond()).passports[0]
                    self.assertEqual([r.action for r in passport.current_ratings], [stable])
                    self.assertEqual(passport.ratings[-1].status, "WITHDRAWN")
                    codes = {s.code: s.severity.value for s in passport.signals}
                    if age <= 30:
                        self.assertEqual(codes, {"RATING_WITHDRAWN": "WARNING"})
                    else:
                        self.assertEqual(codes, {})

    def test_only_same_agency_and_object_supersede_a_recent_issuer_action(self) -> None:
        adverse = action(released=NOW.date() - timedelta(days=1), rating_action="Рейтинг отозван")
        for replacement, keep in (
            (action(released=NOW.date()), False),
            (action(released=NOW.date(), object_id="other"), True),
            (action(released=NOW.date(), agency="Other"), True),
            (action(released=NOW.date() + timedelta(days=1)), True),
        ):
            with self.subTest(replacement=replacement):
                report = self.analyze(
                    FakeRatingsClient(issuer=(adverse, replacement)), enriched_bond()
                )
                codes = {s.code for s in report.passports[0].signals}
                self.assertEqual("RATING_WITHDRAWN" in codes, keep)

    def test_applies_withdrawal_only_to_exact_current_issue(self) -> None:
        isin = "RU000A123456"
        withdrawn = action(
            object_id="current-issue",
            isin=isin,
            rating_action="Кредитный рейтинг отозван",
        )
        report = self.analyze(
            FakeRatingsClient(issues={isin: (withdrawn,)}),
            enriched_bond(isin=isin),
        )
        codes = {signal.code for signal in report.passports[0].signals}

        self.assertEqual(report.passports[0].ratings[0].status, "WITHDRAWN")
        self.assertIn("RATING_WITHDRAWN", codes)
        self.assertIn("NO_CURRENT_RATING", codes)

    def test_emits_default_speculative_and_stale_signals(self) -> None:
        risky = action(value="ruBB-", released=date(2024, 1, 1))
        report = self.analyze(
            FakeRatingsClient(issuer=(risky,)),
            enriched_bond(has_default=True),
            max_age=365,
        )
        signals = {signal.code: signal.severity.value for signal in report.passports[0].signals}

        self.assertEqual(signals["MOEX_DEFAULT_FLAG"], "CRITICAL")
        self.assertEqual(signals["SPECULATIVE_RATING"], "WARNING")
        self.assertEqual(signals["RATING_STALE"], "WARNING")

    def test_technical_default_history_is_warning_not_exact_active_default(self) -> None:
        report = self.analyze(
            FakeRatingsClient(issuer=(action(),)),
            enriched_bond(has_technical_default=True),
        )
        signals = {signal.code: signal.severity.value for signal in report.passports[0].signals}

        self.assertEqual(signals["MOEX_TECHNICAL_DEFAULT_HISTORY"], "WARNING")
        self.assertNotIn("MOEX_DEFAULT_FLAG", signals)

    def test_source_failure_is_not_misreported_as_no_rating(self) -> None:
        report = self.analyze(FakeRatingsClient(fail=True), enriched_bond())
        codes = {signal.code for signal in report.passports[0].signals}

        self.assertIn("RATING_DATA_UNAVAILABLE", codes)
        self.assertNotIn("NO_CURRENT_RATING", codes)
        self.assertEqual(report.rating_coverage_share, Decimal("0"))

    def test_caches_issuer_search_and_keeps_report_analysis_only(self) -> None:
        client = FakeRatingsClient(issuer=(action(),))
        second = enriched_bond(
            "BOND2",
            isin="RU000A999999",
            value="50000",
            emitter_id=1,
        )
        report = self.analyze(client, enriched_bond(), second)
        payload = json.loads(render_credit_report_json(report))

        self.assertEqual(client.inn_calls, ["1234567890"])
        self.assertEqual(report.rating_coverage_share, Decimal("1"))
        self.assertEqual(payload["execution_state"], "ANALYSIS_ONLY")
        self.assertNotIn('"score":', json.dumps(payload).casefold())
        self.assertNotIn("recommendation", payload)


if __name__ == "__main__":
    unittest.main()
