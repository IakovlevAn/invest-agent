"""Evidence-led bond loss review. No broker writes or order creation.

Price thresholds open a review; they never prescribe a fixed fraction to sell.
All comparisons use matched exchange closes, not account-value changes.
"""

from __future__ import annotations

import json
import tomllib
from dataclasses import dataclass
from datetime import date, datetime, timedelta
from decimal import Decimal, InvalidOperation
from pathlib import Path
from statistics import median
from urllib.parse import urlparse

from invest_agent.asset_dynamics import PortfolioAssetDynamicsReport
from invest_agent.bond_report import BondMarketReport
from invest_agent.credit import CreditPortfolioReport, rating_events
from invest_agent.market.moex import (
    MOSCOW_TZ,
    MoexApiError,
    MoexContractError,
    MoexIssClient,
    MoexPriceHistory,
)

ZERO = Decimal("0")
BENCHMARKS = {"RGBI": "SNDX", "RUCBCPNS": "RTSI"}


@dataclass(frozen=True)
class RiskReviewPolicy:
    review_7d: Decimal = Decimal("-2")
    review_30d: Decimal = Decimal("-5")
    dislocation_7d: Decimal = Decimal("-5")
    dislocation_30d: Decimal = Decimal("-8")
    dislocation_stress: Decimal = Decimal("0.35")
    deterioration_stress: Decimal = Decimal("0.50")
    max_history_age_days: int = 5
    max_spread_percent: Decimal = Decimal("2")
    min_daily_trades: int = 5
    max_sale_share_daily_turnover: Decimal = Decimal("0.10")

    @classmethod
    def from_toml(cls, path: Path):
        with path.open("rb") as stream:
            raw = tomllib.load(stream)["risk_review"]
        defaults = cls()
        values = {
            key: (
                raw.get(key, value) if isinstance(value, int) else Decimal(str(raw.get(key, value)))
            )
            for key, value in vars(defaults).items()
        }
        for key, value in values.items():
            if isinstance(value, bool) or (isinstance(value, Decimal) and not value.is_finite()):
                raise ValueError(f"risk_review.{key} is invalid")
        for key in ("max_history_age_days", "min_daily_trades"):
            if not isinstance(values[key], int) or values[key] <= 0:
                raise ValueError(f"risk_review.{key} must be a positive integer")
        for period in ("7d", "30d"):
            if not -100 < values[f"dislocation_{period}"] < values[f"review_{period}"] < 0:
                raise ValueError("risk_review drawdown thresholds are invalid")
        if not 0 < values["dislocation_stress"] <= values["deterioration_stress"] <= 1:
            raise ValueError("risk_review stress assumptions are invalid")
        if not 0 < values["max_sale_share_daily_turnover"] <= 1:
            raise ValueError("risk_review turnover share is invalid")
        if values["max_spread_percent"] <= 0:
            raise ValueError("risk_review spread must be positive")
        return cls(**values)


@dataclass(frozen=True)
class RiskContext:
    observed_at: str
    assessments: tuple[dict, ...]
    benchmarks: tuple[dict, ...]
    limitations: tuple[str, ...]

    def as_dict(self):
        return {
            "methodology_version": "context-review-v3-rating-events",
            "observed_at": self.observed_at,
            "assessments": list(self.assessments),
            "benchmarks": list(self.benchmarks),
            "limitations": list(self.limitations),
            "methodology": (
                "Matched daily clean prices; OFZ yield change and current bond duration "
                "give a first-order rate sensitivity, not causal attribution. Portfolio "
                "peers are a selected sample, not a sector index. Stress is an assumption "
                "about further losses, not default probability or a price forecast."
            ),
        }


def load_review_evidence(path: Path, observed_at: datetime) -> tuple[dict, list[str]]:
    """Only dated, source-backed analyst facts; no LLM text is treated as a fact.

    A checked source URL attests provenance, not truth. The conversation analyst
    must read that source and record the exact scope, status and reporting period.
    Owner-reported exits are kept separately; they are not broker fill receipts.
    """
    if not path.exists():
        return {"facts": [], "owner_exits": []}, []
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
        if raw.get("schema_version") != 1:
            raise ValueError("schema")
        today = observed_at.astimezone(MOSCOW_TZ).date()
        facts = []
        limitations = []
        issue_gaps: dict[str, list[str]] = {}
        invalid_plans: set[str] = set()

        def note_gap(item, message):
            limitations.append(message)
            if isinstance(item, dict) and isinstance(item.get("isin"), str) and item["isin"]:
                issue_gaps.setdefault(item["isin"], []).append(message)
            else:
                raise ValueError("unscoped review error")

        for item in raw.get("facts", []):
            checked = date.fromisoformat(item["checked_on"])
            event = date.fromisoformat(item["event_date"])
            valid = date.fromisoformat(item["valid_until"])
            source = urlparse(item["source_url"])
            if (
                item["kind"]
                not in {
                    "payment_default",
                    "deterioration",
                    "conflict",
                    "resilience",
                    "industry_pressure",
                    "rate_pressure",
                    "liquidity_pressure",
                }
                or item["status"] != "verified"
                or not item.get("isin")
                or not item.get("fact")
                or not item.get("reporting_period")
                or source.scheme != "https"
                or not source.hostname
                or source.username
                or source.password
                or not event <= checked <= today <= valid
                or (valid - checked).days > 30
            ):
                note_gap(item, "Непроверенное или просроченное заключение исключено")
                continue
            facts.append(item)
        owner_exits = []
        for item in raw.get("owner_exits", []):
            if not item.get("isin") or not item.get("owner_statement"):
                raise ValueError("owner exit")
            if date.fromisoformat(item["reported_on"]) > today:
                raise ValueError("future owner exit")
            owner_exits.append(item)
        plans = []
        for item in raw.get("position_plans", []):
            try:
                issued = datetime.fromisoformat(item["reviewed_at"])
                expires = datetime.fromisoformat(item["valid_until"])
                if expires.tzinfo is not None and expires <= observed_at:
                    note_gap(item, "План позиции истёк; требуется новый разбор")
                    continue
                initial = Decimal(str(item["quantity_at_review"]))
                target = Decimal(str(item["target_quantity"]))
                reference_price = Decimal(str(item["reference_clean_price"]))
                sources = [urlparse(url) for url in item["source_urls"]]
                valid = (
                    item.get("plan_id")
                    and item.get("isin")
                    and item.get("rationale")
                    and item.get("reviewer") == "codex_analyst"
                    and item.get("basis")
                    in {"PROTECTIVE_TRANCHE", "CREDIT_LIQUIDITY", "HOLD_REVIEW"}
                    and issued.tzinfo is not None
                    and expires.tzinfo is not None
                    and issued <= observed_at < expires
                    and timedelta(0) < expires - issued <= timedelta(days=7)
                    and initial.is_finite()
                    and target.is_finite()
                    and initial > 0
                    and reference_price.is_finite()
                    and reference_price > 0
                    and 0 <= target <= initial
                    and initial == initial.to_integral_value()
                    and target == target.to_integral_value()
                    and sources
                    and all(s.scheme == "https" and s.hostname for s in sources)
                    and _valid_target(item["basis"], initial, target)
                )
                if not valid:
                    raise ValueError("plan")
                plans.append(item)
            except (ValueError, KeyError, TypeError, AttributeError, InvalidOperation):
                note_gap(item, "План позиции недействителен; требуется новый разбор")
                invalid_plans.add(item["isin"])
        return {
            "facts": facts,
            "owner_exits": owner_exits,
            "position_plans": plans,
            "issue_gaps": issue_gaps,
            "invalid_plans": sorted(invalid_plans),
        }, limitations
    except (ValueError, TypeError, KeyError, AttributeError, OSError):
        return {"facts": [], "owner_exits": [], "load_failed": True}, [
            "Файл заключений повреждён: сведения о ручных продажах требуют сверки"
        ]


def _valid_target(basis, initial, target):
    return (
        (basis == "HOLD_REVIEW" and target == initial)
        or (basis == "PROTECTIVE_TRANCHE" and 0 < target < initial)
        or (basis == "CREDIT_LIQUIDITY" and 0 <= target < initial)
    )


def collect_context(
    client: MoexIssClient, snapshot, bonds, credit, dynamics, policy, evidence_path
):
    histories = {}
    limitations = []
    for code, board in BENCHMARKS.items():
        try:
            histories[code] = client.fetch_price_history(
                code,
                board_id=board,
                market="index",
                from_date=snapshot.as_of.astimezone(MOSCOW_TZ).date() - timedelta(days=100),
            )
        except (MoexApiError, MoexContractError, ValueError):
            limitations.append(f"История {code} недоступна")
    evidence, gaps = load_review_evidence(evidence_path, snapshot.as_of)
    if evidence.get("load_failed"):
        limitations.extend(gaps)
    return analyze_context(bonds, credit, dynamics, histories, policy, evidence, tuple(limitations))


def _pct(current, baseline):
    return (current / baseline - 1) * 100


def _points(asset, today):
    return {
        h.point.trade_date: h.point
        for h in asset.history
        if h.point.trade_date <= today
        and h.point.close_price.is_finite()
        and h.point.close_price > 0
        and h.point.trades is not None
        and h.point.trades > 0
    }


def analyze_context(
    bonds: BondMarketReport,
    credit: CreditPortfolioReport,
    dynamics: PortfolioAssetDynamicsReport,
    histories: dict[str, MoexPriceHistory],
    policy: RiskReviewPolicy,
    evidence: dict | None = None,
    limitations: tuple[str, ...] = (),
) -> RiskContext:
    if dynamics.portfolio_as_of != bonds.portfolio_as_of.isoformat():
        raise ValueError("risk context portfolio timestamp mismatch")
    now = datetime.fromisoformat(dynamics.portfolio_as_of)
    today = now.astimezone(MOSCOW_TZ).date()
    evidence = evidence or {"facts": [], "owner_exits": []}
    assets = {a.ticker: a for a in dynamics.assets}
    passports = {p.ticker: p for p in credit.passports}
    records = {r.position.ticker: r for r in bonds.positions}
    index_points = {
        code: {
            p.trade_date: p
            for p in h.points
            if p.trade_date <= today and p.close_price.is_finite() and p.close_price > 0
        }
        for code, h in histories.items()
    }
    output = []
    for ticker, record in records.items():
        a = assets.get(ticker)
        passport = passports.get(ticker)
        facts = [f for f in evidence.get("facts", []) if f["isin"] == record.moex.facts.isin]
        isin = record.moex.facts.isin
        matching = [p for p in evidence.get("position_plans", []) if p["isin"] == isin]
        plan = matching[0] if len(matching) == 1 else None
        invalid_plan = len(matching) > 1 or isin in evidence.get("invalid_plans", ())
        if plan and not _valid_target(
            plan["basis"],
            Decimal(str(plan["quantity_at_review"])),
            Decimal(str(plan["target_quantity"])),
        ):
            invalid_plan = True
        if invalid_plan:
            plan = None
        owner_exit = any(
            x["isin"] == record.moex.facts.isin for x in evidence.get("owner_exits", [])
        )
        rating_signals = [] if passport is None else [s.code for s in passport.signals]
        events = rating_events(passport.ratings, today) if passport else ()
        adverse_credit = bool(events) or bool(
            set(rating_signals) & {"RATING_DOWNGRADE", "RATING_WATCH", "RATING_WITHDRAWN"}
        )
        recent_downgrade = any(
            event.code == "RATING_DOWNGRADE" and event.recent(today) for event in events
        )
        credit_gap = passport is None or bool(
            set(rating_signals)
            & {
                "RATING_DATA_UNAVAILABLE",
                "RATING_STALE",
                "NO_CURRENT_RATING",
            }
        )
        dates = _points(a, today) if a else {}
        last = max(dates) if dates else None
        windows = {}
        gaps = list(limitations)
        gaps.extend(evidence.get("issue_gaps", {}).get(isin, ()))
        if not last or (today - last).days > policy.max_history_age_days:
            gaps.append("Нет свежей торговой истории выпуска")
        points = list(dates.values())
        if points and any(p.face_value is None or p.face_value <= 0 for p in points[-25:]):
            gaps.append("Не подтверждён исторический номинал")
        faces = {p.face_value for p in points[-25:] if p.face_value is not None}
        face_changed = len(faces) > 1
        market = record.moex.market
        bond_facts = record.moex.facts
        mechanics_review = face_changed or (
            bond_facts.offer_date is not None and abs((bond_facts.offer_date - today).days) <= 7
        )
        if mechanics_review:
            gaps.append("Амортизация или близкая оферта: требуется сверка денежных потоков")
        fixed = record.yield_interpretation == "MOEX_EFFECTIVE_YIELD" and bool(
            bond_facts.bond_type and "фикс" in bond_facts.bond_type.lower()
        )
        for days in (7, 30):
            available = [d for d in dates if d <= today - timedelta(days=days)]
            if not last or not available:
                continue
            base = max(available)
            if (today - timedelta(days=days) - base).days > policy.max_history_age_days:
                continue
            change = _pct(dates[last].close_price, dates[base].close_price)
            window = {"from": str(base), "to": str(last), "clean_price_change_percent": str(change)}
            expected = []
            for code in BENCHMARKS:
                index = index_points.get(code, {})
                if base not in index or last not in index:
                    continue
                index_change = _pct(index[last].close_price, index[base].close_price)
                window[f"{code}_change_percent"] = str(index_change)
                if code == "RUCBCPNS":
                    expected.append(index_change)
                if (
                    code == "RGBI"
                    and fixed
                    and market
                    and market.duration_days
                    and index[base].yield_percent is not None
                    and index[last].yield_percent is not None
                ):
                    y0 = index[base].yield_percent
                    rate_effect = (
                        -(market.duration_days / Decimal(365))
                        / (1 + y0 / 100)
                        * (index[last].yield_percent - y0)
                    )
                    window["rate_effect_estimate_percent"] = str(rate_effect)
                    window["government_yield_change_pp"] = str(index[last].yield_percent - y0)
                    expected.append(rate_effect)
            # Both broad references are required; absence never means a flat market.
            if all(f"{code}_change_percent" in window for code in BENCHMARKS) and expected:
                window["conservative_market_residual_pp"] = str(change - min(expected))
            peers = {}
            for peer_ticker, peer in records.items():
                if peer.moex.facts.emitter_id == bond_facts.emitter_id:
                    continue
                pa = assets.get(peer_ticker)
                pc = passports.get(peer_ticker)
                if not pa or not pc or not passport or not market or not peer.moex.market:
                    continue
                bands = {x.band for x in passport.current_ratings}
                peer_bands = {x.band for x in pc.current_ratings}
                duration = market.duration_days
                pd = peer.moex.market.duration_days
                if (
                    bands != peer_bands
                    or not duration
                    or not pd
                    or not Decimal("0.5") <= pd / duration <= 2
                    or record.yield_interpretation != peer.yield_interpretation
                ):
                    continue
                pp = _points(pa, today)
                if base in pp and last in pp:
                    peers.setdefault(peer.moex.facts.emitter_id, []).append(
                        _pct(pp[last].close_price, pp[base].close_price)
                    )
            window["peer_issuers"] = len(peers)
            if len(peers) >= 3:
                peer_change = median([median(v) for v in peers.values()])
                window["portfolio_peer_median_percent"] = str(peer_change)
                window["portfolio_peer_residual_pp"] = str(change - peer_change)
            windows[str(days)] = window
        monitored = any(
            Decimal(w["clean_price_change_percent"])
            <= (policy.review_7d if days == "7" else policy.review_30d)
            for days, w in windows.items()
        )
        # Live prices may trigger urgent review but cannot be compared to yesterday's index.
        live_alert = bool(
            a
            and any(
                x.change_percent <= (policy.review_7d if x.days == 7 else policy.review_30d)
                for x in a.changes
                if x.days in (7, 30)
            )
        )
        dislocation = any(
            Decimal(w["conservative_market_residual_pp"])
            <= (policy.dislocation_7d if days == "7" else policy.dislocation_30d)
            for days, w in windows.items()
            if "conservative_market_residual_pp" in w
        )
        persistent = len(points) >= 3 and all(
            points[i].close_price < points[i - 1].close_price for i in (-2, -1)
        )
        spread = None
        quote_fresh = bool(
            market
            and market.system_moment
            and (timedelta(minutes=-5) <= now - market.system_moment <= timedelta(minutes=15))
        )
        if (
            market
            and market.bid_percent
            and market.offer_percent
            and market.offer_percent >= market.bid_percent > 0
        ):
            spread = (market.offer_percent / market.bid_percent - 1) * 100
        recent = points[-5:]
        trades = median([p.trades for p in recent]) if recent else 0
        turnovers = [p.turnover_rub for p in recent if p.turnover_rub is not None]
        turnover = median(turnovers) if len(turnovers) >= 3 else None
        liquid = bool(
            quote_fresh
            and spread is not None
            and spread <= policy.max_spread_percent
            and trades >= policy.min_daily_trades
            and turnover
            and record.position.market_value_rub
            <= (turnover * policy.max_sale_share_daily_turnover)
        )
        intraday_review = bool(
            a and last and _pct(a.current_price, dates[last].close_price) <= policy.review_7d
        )
        conflict = any(f["kind"] == "conflict" for f in facts)
        deterioration = recent_downgrade or any(f["kind"] == "deterioration" for f in facts)
        default = any(f["kind"] == "payment_default" for f in facts)
        mode, stress = "NORMAL", None
        reasons = []
        review = monitored or live_alert or adverse_credit or bool(facts)
        if owner_exit:
            mode = "OWNER_EXIT_PENDING"
            reasons.append(
                "Владелец сообщил о продаже; остаток БКС требует сверки, "
                "повторная продажа запрещена"
            )
        elif conflict:
            mode = "EVIDENCE_CONFLICT"
            reasons.append(
                "Первичные источники противоречат друг другу; требуется разрешить противоречие"
            )
        elif default:
            mode, stress = "VERIFIED_DEFAULT", Decimal("1")
            reasons.append(
                "Проверена актуальная невыплата по точному выпуску; тезис удержания нарушен"
            )
        elif invalid_plan or evidence.get("load_failed"):
            mode = "EVIDENCE_CONFLICT"
            reasons.append("Нужен единый действующий план позиции и проверка данных владельца")
        elif review and (gaps or credit_gap or not windows):
            mode = "DATA_REVIEW"
            reasons.append("Нужен срочный разбор, для оценки риска не хватает данных")
        elif deterioration:
            mode, stress = "CREDIT_DETERIORATION", policy.deterioration_stress
            reasons.append(
                "Подтверждённое ухудшение кредита: пересчитать допустимый остаток по риск-бюджету"
            )
        elif dislocation and persistent:
            mode, stress = "PERSISTENT_DISLOCATION", policy.dislocation_stress
            reasons.append(
                "Устойчивое отставание от рынка; проверить сценарии потерь "
                "и составить план без ожидания пересмотра рейтинга"
            )
        elif adverse_credit:
            mode = "ISSUER_REVIEW"
            reasons.append(
                "Проверить действия рейтинговых агентств и долговую нагрузку. "
                "Свежего подтверждения ухудшения кредита нет"
            )
        elif review:
            has_market = all("conservative_market_residual_pp" in w for w in windows.values())
            mode = (
                "MARKET_REVIEW"
                if has_market and not dislocation and not intraday_review
                else "ISSUER_REVIEW"
            )
            reasons.append(
                "Разобрать ставки, сектор и эмитента; падение само по себе не задаёт объём продажи"
            )
        if any(f["kind"] == "resilience" for f in facts):
            reasons.append(
                "Есть проверенные аргументы за удержание; "
                "сопоставить их с отставанием и риском потерь"
            )
        if any(f["kind"] == "industry_pressure" for f in facts):
            reasons.append(
                "Подтверждено давление на отрасль; сопоставить устойчивость эмитента с конкурентами"
            )
        if (
            mode in {"PERSISTENT_DISLOCATION", "CREDIT_DETERIORATION", "VERIFIED_DEFAULT"}
            and not liquid
        ):
            reasons.append(
                "Ликвидность выхода не подтверждена: "
                "конкретный объём продажи требует свежего стакана"
            )
        if review or mode != "NORMAL":
            gaps.extend(
                [
                    "Отраслевой индекс не подключён; "
                    "выборка портфельных аналогов не заменяет сектор",
                    "Нужны свежие МСФО, график рефинансирования, платежи и пояснение менеджмента",
                ]
            )
            if not facts:
                gaps.append("Свежего проверенного заключения по первичным раскрытиям нет")
        if plan and mode not in {"OWNER_EXIT_PENDING", "VERIFIED_DEFAULT", "EVIDENCE_CONFLICT"}:
            reviewed_day = datetime.fromisoformat(plan["reviewed_at"]).astimezone(MOSCOW_TZ).date()
            # CBR reports calendar days. A same-day warning with an uncited
            # source needs review because its order relative to the plan is unknown.
            new_rating_event = any(
                event.rating.action.release_date > reviewed_day
                or (
                    event.rating.action.release_date == reviewed_day
                    and event.rating.action.release_url not in plan["source_urls"]
                )
                for event in events
            )
            new_deterioration = any(
                f["kind"] == "deterioration" and f.get("source_url") not in plan["source_urls"]
                for f in facts
            )
            additional_drop = bool(
                a
                and _pct(a.current_price, Decimal(str(plan["reference_clean_price"])))
                <= Decimal("-5")
            )
            if new_rating_event or new_deterioration or additional_drop:
                gaps.append("После разбора возник новый риск или падение ещё на 5%; обновить план")
                mode = "ISSUER_REVIEW"
                plan = None
            elif record.position.quantity > Decimal(str(plan["quantity_at_review"])):
                gaps.append("Количество выросло после разбора; план нужно пересчитать")
                plan = None
            else:
                mode = (
                    "ANALYST_EXIT" if Decimal(str(plan["target_quantity"])) == 0 else "ANALYST_PLAN"
                )
                reasons.append(plan["rationale"])
        output.append(
            {
                "ticker": ticker,
                "isin": bond_facts.isin,
                "total_quantity": str(record.position.quantity),
                "mode": mode,
                "windows": windows,
                "live_price_percent": str(a.current_price) if a else None,
                "last_exchange_date": str(last) if last else None,
                "persistent_decline": persistent,
                "face_value_changed": face_changed,
                "liquidity": {
                    "spread_percent": str(spread) if spread is not None else None,
                    "quote_fresh": quote_fresh,
                    "recent_median_trades": str(trades),
                    "recent_median_turnover_rub": str(turnover) if turnover else None,
                    "whole_position_exit_capacity_verified": liquid,
                },
                "stress_floor": str(stress) if stress is not None else None,
                "rating_signals": rating_signals,
                "rating_events": [event.as_dict(today) for event in events],
                "position_plan": plan,
                "facts": facts,
                "reasons": reasons,
                "limitations": list(dict.fromkeys(gaps)),
                "next_coupon_date": str(bond_facts.next_coupon_date)
                if bond_facts.next_coupon_date
                else None,
                "payment_status": "verified_nonpayment" if default else "unverified",
                "offer_date": str(bond_facts.offer_date) if bond_facts.offer_date else None,
                "maturity_date": str(bond_facts.maturity_date)
                if bond_facts.maturity_date
                else None,
            }
        )
    benchmarks = tuple(
        {
            "code": code,
            "source_url": history.source_url,
            "fetched_at": history.fetched_at.isoformat(),
            "history": [
                {
                    "date": str(p.trade_date),
                    "close": str(p.close_price),
                    "yield_percent": str(p.yield_percent) if p.yield_percent is not None else None,
                    "duration_days": str(p.duration_days) if p.duration_days else None,
                }
                for p in history.points
                if p.trade_date <= today
            ],
        }
        for code, history in histories.items()
    )
    return RiskContext(dynamics.portfolio_as_of, tuple(output), benchmarks, limitations)
