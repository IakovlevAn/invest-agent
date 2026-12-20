"""Owner-approved 1-session / 5-trading-session alerts and monotone protection bases."""

from __future__ import annotations

import json
import tomllib
from dataclasses import dataclass, replace
from datetime import datetime
from decimal import Decimal
from pathlib import Path

from invest_agent.local_state import load_state, save_state, state_lock
from invest_agent.market.moex import MOSCOW_TZ
from invest_agent.market_observation import validate_market_observation


@dataclass(frozen=True)
class ProtectionPolicy:
    attention_session: Decimal = Decimal("-2")
    attention_five_sessions: Decimal = Decimal("-4")
    protection_session: Decimal = Decimal("-5")
    protection_five_sessions: Decimal = Decimal("-7")
    exit_from_base: Decimal = Decimal("-10")
    max_quote_age_seconds: int = 60
    max_history_age_days: int = 5

    @classmethod
    def from_toml(cls, path):
        with Path(path).open("rb") as stream:
            raw = tomllib.load(stream)["protection"]
        values = {
            k: raw.get(k, v) if isinstance(v, int) else Decimal(str(raw.get(k, v)))
            for k, v in vars(cls()).items()
        }
        for k, v in values.items():
            if isinstance(v, bool) or (isinstance(v, Decimal) and not v.is_finite()):
                raise ValueError(f"protection.{k} is invalid")
        for period in ("session", "five_sessions"):
            if not -100 < values[f"protection_{period}"] < values[f"attention_{period}"] < 0:
                raise ValueError("Protection thresholds must be ordered negative percentages")
        if not -100 < values["exit_from_base"] < 0:
            raise ValueError("Invalid protective exit threshold")
        if any(
            not isinstance(values[k], int) or values[k] <= 0
            for k in ("max_quote_age_seconds", "max_history_age_days")
        ):
            raise ValueError("Invalid protective source age")
        return cls(**values)


def historical_owned_references(root: Path, observed_at: str) -> dict:
    """Earliest verified clean quote in the currently observed ownership episode.

    This is a dated held-position reference, never claimed to be an entry price.
    Missing holdings in incomplete old summaries do not establish a disposal.
    """
    snapshots = []
    for path in root.glob("*/summary.json"):
        try:
            data = json.loads(path.read_bytes())
            run = json.loads((path.parent / "run.json").read_bytes())
            stamp = data.get("observed_at") or data.get("portfolio_as_of")
            if run.get("status") != "success" or data.get("status") != "success" or not stamp:
                continue
            if datetime.fromisoformat(stamp) >= datetime.fromisoformat(observed_at):
                continue
            snapshots.append((stamp, data, path))
        except (ValueError, OSError, TypeError):
            continue
    result = {}
    for stamp, data, path in sorted(snapshots, key=lambda x: x[0]):
        assets = (data.get("asset_dynamics") or {}).get("assets") or []
        present = {a.get("ticker") for a in assets if Decimal(str(a.get("quantity") or 0)) > 0}
        if data.get("coverage", {}).get("all_assets"):
            result = {k: v for k, v in result.items() if k in present}
        for a in assets:
            if (
                a.get("instrument_type") != "BOND"
                or a.get("current_price_unit") != "PERCENT_OF_FACE"
            ):
                continue
            price = Decimal(str(a.get("current_price") or 0))
            if a.get("ticker") in present and price.is_finite() and price > 0:
                result.setdefault(
                    a["ticker"],
                    {
                        "price": str(price),
                        "owned_since": stamp,
                        "basis": "HISTORICAL_OWNED_REFERENCE",
                        "source": str(path.resolve()),
                    },
                )
    return result


def assess_protection(asset, record, quote, instrument, anchor, *, now, policy, owner_exit=False):
    """Pure evaluation. No quote or missing history can silently clear a hard-stop latch."""
    today = now.astimezone(MOSCOW_TZ).date()
    history = sorted(
        {
            h.point.trade_date: h.point
            for h in asset.history
            if h.point.trade_date < today
            and h.point.trades
            and h.point.trades > 0
            and h.point.close_price.is_finite()
            and h.point.close_price > 0
        }.values(),
        key=lambda p: p.trade_date,
    )
    result = {
        "isin": record.moex.facts.isin,
        "ticker": asset.ticker,
        "name": asset.name,
        "quantity": str(asset.quantity),
        "level": 0,
        "action": "NORMAL",
        "reasons": [],
        "limitations": [],
        "session_change_percent": None,
        "five_sessions_change_percent": None,
        "base_change_percent": None,
        "base": anchor,
        "trading_is_open": False,
    }
    if owner_exit:
        result.update(level=1, action="OWNER_EXIT_PENDING")
        result["reasons"].append("Владелец продал бумагу; повторную продажу не предлагать")
        return result, anchor
    excluded = (
        not record.position.tradable
        or record.position.currency != "RUB"
        or record.moex.facts.emitter_id <= 0
        or "ОФЗ" in (record.moex.facts.name or "").upper()
        or record.yield_interpretation != "MOEX_EFFECTIVE_YIELD"
        or (
            instrument is not None
            and any(
                word in (getattr(instrument, "coupon_type_name", None) or "").casefold()
                for word in ("float", "плава", "перемен")
            )
        )
    )
    if excluded:
        result.update(level=1, action="INDIVIDUAL_POLICY_REVIEW")
        result["reasons"].append("Для этого типа облигации нужны отдельные защитные уровни")
        return result, anchor
    if not history or (today - history[-1].trade_date).days > policy.max_history_age_days:
        result.update(
            level=3 if anchor and anchor.get("hard_breached") else 1, action="SOURCE_FAILURE"
        )
        result["limitations"].append(
            "Нет актуальной истории закрытий; защиту нельзя считать проверенной"
        )
        return result, anchor
    if quote is None or instrument is None:
        result.update(
            level=3 if anchor and anchor.get("hard_breached") else 1, action="SOURCE_FAILURE"
        )
        result["limitations"].append("Нет котировки БКС или карточки выпуска")
        return result, anchor
    if (quote.ticker, quote.class_code) != (instrument.ticker, instrument.primary_board) or (
        instrument.isin != record.moex.facts.isin
    ):
        raise ValueError("Protection instrument identity mismatch")
    result["trading_is_open"] = quote.trading_is_open
    current = history[-1].close_price
    if quote.trading_is_open:
        try:
            validate_market_observation(
                quote, now=now, maximum_age_seconds=policy.max_quote_age_seconds
            )
        except ValueError:
            result.update(
                level=3 if anchor and anchor.get("hard_breached") else 1, action="SOURCE_FAILURE"
            )
            result["limitations"].append("Котировка устарела; прежняя тревога остаётся в силе")
            return result, anchor
        if quote.bid is None or quote.bid <= 0 or quote.offer is None or quote.offer < quote.bid:
            result.update(
                level=3 if anchor and anchor.get("hard_breached") else 2, action="LIQUIDITY_REVIEW"
            )
            result["limitations"].append("Нет корректной двусторонней цены выхода")
            return result, anchor
        if (quote.offer / quote.bid - 1) * 100 > Decimal("2"):
            result.update(
                level=3 if anchor and anchor.get("hard_breached") else 2, action="LIQUIDITY_REVIEW"
            )
            result["limitations"].append("Широкий спред: ценовой сигнал требует проверки стакана")
            return result, anchor
        current = quote.bid
        previous = history[-1]
        five = history[-5] if len(history) >= 5 else None
        result["price_basis"] = "BCS_FRESH_BID"
        accrued = getattr(instrument, "accrued_interest", None)
        if (
            instrument.face_value > 0
            and accrued is not None
            and accrued >= 0
            and quote.currency == "RUB"
        ):
            result["dirty_bid_rub_per_unit"] = str(instrument.face_value * current / 100 + accrued)
            result["bid_yield_percent"] = (
                str(quote.bid_yield) if quote.bid_yield is not None else None
            )
            result["bid_observed_at"] = quote.observed_at.isoformat()
    else:
        previous = history[-2] if len(history) >= 2 else None
        five = history[-6] if len(history) >= 6 else None
        result["price_basis"] = "LAST_COMPLETED_SESSION_CLOSE"
    result["price_percent"] = str(current)
    result["last_history_date"] = str(history[-1].trade_date)
    result["quote_received_at"] = str(quote.received_at)
    if five and (today - five.trade_date).days > 14:
        five = None
    faces = {p.face_value for p in history[-6:] if p.face_value is not None}
    mechanics = (
        len(faces) != 1
        or None in [p.face_value for p in history[-6:]]
        or instrument.face_value not in faces
        or (
            record.moex.facts.offer_date is not None
            and abs((record.moex.facts.offer_date - today).days) <= 7
        )
    )
    if mechanics:
        result.update(
            level=3 if anchor and anchor.get("hard_breached") else 2, action="CASHFLOW_REVIEW"
        )
        result["limitations"].append(
            "Изменение номинала или близкая оферта: сверить потоки до ценового решения"
        )
        return result, anchor

    def pct(base):
        return (current / base - 1) * 100

    changes = []
    for key, point, alert, protect in (
        ("session", previous, policy.attention_session, policy.protection_session),
        ("five_sessions", five, policy.attention_five_sessions, policy.protection_five_sessions),
    ):
        if point is None:
            result["limitations"].append(f"Недостаточно торговых наблюдений: {key}")
            continue
        change = pct(point.close_price)
        result[f"{key}_change_percent"] = str(change)
        result[f"{key}_reference_date"] = str(point.trade_date)
        changes.append(change)
        if change <= alert:
            result["level"] = max(result["level"], 2 if change <= protect else 1)
    if anchor is None:
        result["level"] = max(result["level"], 1)
        result["limitations"].append(
            "Защитная база требует исторического владения или подтверждённой цены входа"
        )
    else:
        anchor = dict(anchor)
        base = Decimal(anchor["price"])
        if not base.is_finite() or base <= 0:
            raise ValueError("Invalid protective base; never replace it with current price")
        since = datetime.fromisoformat(anchor["owned_since"]).astimezone(MOSCOW_TZ).date()
        eligible = [p.close_price for p in history if p.trade_date > since]
        if len(eligible) >= 2:
            # Raise only on two completed closes; a single intraday spike is insufficient.
            base = max(base, max(min(a, b) for a, b in zip(eligible, eligible[1:], strict=False)))
        anchor["price"] = str(base)
        change = pct(base)
        result["base_change_percent"] = str(change)
        if change <= policy.exit_from_base:
            anchor["hard_breached"] = True
            anchor.setdefault("breached_at", now.isoformat())
        if anchor.get("hard_breached"):
            result["level"] = 3
        result["base"] = anchor
    result["action"] = ("NORMAL", "ATTENTION", "PROTECTION_REVIEW", "CRITICAL_REVIEW")[
        result["level"]
    ]
    if result["level"]:
        result["reasons"].append(
            {
                1: "Проверить причины и приостановить докупку",
                2: "Срочно разобрать причины и сформировать конкретный вариант сокращения",
                3: (
                    "Обязателен защитный план: частичное сокращение или обоснованное удержание; "
                    "полный выход требует отдельного кредитного или ликвидного основания"
                ),
            }[result["level"]]
        )
    exception = (anchor or {}).get("hold_exception")
    if result["level"] == 3 and exception:
        try:
            approved = datetime.fromisoformat(exception["approved_at"])
            expires = datetime.fromisoformat(exception["valid_until"])
            valid_exception = (
                bool(exception["owner_statement"].strip())
                and bool(exception["rationale"].strip())
                and approved.tzinfo is not None
                and expires.tzinfo is not None
                and approved <= now < expires
            )
        except (ValueError, KeyError, TypeError, AttributeError):
            valid_exception = False
        if valid_exception:
            result.update(action="OWNER_HOLD_EXCEPTION", level=2)
            result["reasons"] = [
                "Владелец отдельно согласовал удержание до указанного срока; "
                "защитная база и факт пробития сохранены"
            ]
            result["hold_exception"] = exception
        else:
            result["limitations"].append("Исключение удержания истекло или некорректно")
    return result, anchor


def run_protection(snapshot, bonds, dynamics, quotes, instruments, policy, root, owner_exits=()):
    path = root / "state" / "protection.json"
    now = max([snapshot.as_of, *[q.received_at or q.observed_at for q in quotes]])
    with state_lock(path.with_suffix(".lock")):
        state = load_state(path)
        if state.get("account_ref") not in (None, snapshot.account_ref):
            raise ValueError("Protective references belong to a different account")
        anchors = state.setdefault("anchors", {})
        seeds = historical_owned_references(root / "portfolio-history", snapshot.as_of.isoformat())
        by_ticker = {a.ticker: a for a in dynamics.assets}
        by_pair = {(q.ticker, q.class_code): q for q in quotes}
        by_isin = {i.isin: i for i in instruments}
        previous = state.get("alert_state", {})
        alerts, new_alerts = [], []
        for record in bonds.positions:
            ticker = record.position.ticker
            asset = by_ticker.get(ticker)
            if asset is None:
                continue
            isin = record.moex.facts.isin
            inst = by_isin.get(isin)
            quote = by_pair.get((inst.ticker, inst.primary_board)) if inst else None
            anchor = anchors.get(isin) or seeds.get(ticker)
            row, anchor = assess_protection(
                asset,
                record,
                quote,
                inst,
                anchor,
                now=now,
                policy=policy,
                owner_exit=isin in owner_exits,
            )
            if anchor is not None:
                anchors[isin] = anchor
            alerts.append(row)
            # Persist events, not quote ticks: same-level noise is quiet, further
            # deterioration of >=2 pp or a changed failure state is material.
            worst = min(
                [
                    Decimal(row[k])
                    for k in (
                        "session_change_percent",
                        "five_sessions_change_percent",
                        "base_change_percent",
                    )
                    if row[k] is not None
                ],
                default=Decimal("0"),
            )
            old = previous.get(isin)
            changed = old is None or old["action"] != row["action"] or row["level"] > old["level"]
            worse = old is not None and worst <= Decimal(old["worst_change"]) - 2
            if row["level"] > 0 and (changed or worse):
                new_alerts.append(row)
                previous[isin] = {
                    "action": row["action"],
                    "level": row["level"],
                    "worst_change": str(worst),
                }
            elif row["level"] == 0:
                previous[isin] = {"action": row["action"], "level": 0, "worst_change": str(worst)}
        output = {
            "observed_at": snapshot.as_of.isoformat(),
            "checked_at": now.isoformat(),
            "alerts": alerts,
            "new_alerts": new_alerts,
            "orders_created": False,
            "thresholds": {k: str(v) for k, v in vars(policy).items()},
        }
        state.update(
            account_ref=snapshot.account_ref, updated_at=now.isoformat(), alert_state=previous
        )
        save_state(path, state)
        save_state(root / "state" / "protection-latest.json", {"schema_version": 1, **output})
        return output


def merge_protective_context(context, protection):
    """Mandatory reaction levels survive the market explanation and broker replans."""
    by_isin = {row["isin"]: row for row in protection["alerts"]}
    assessments = []
    for assessment in context.assessments:
        a = dict(assessment)
        p = by_isin.get(a["isin"])
        if p is None:
            if protection.get("status") == "EVIDENCE_FAILURE":
                a.update(mode="DATA_REVIEW")
                a["limitations"] = [*a["limitations"], *protection.get("limitations", [])]
            assessments.append(a)
            continue
        a["protective_level"] = p
        a["reasons"] = list(dict.fromkeys([*a["reasons"], *p["reasons"]]))
        a["limitations"] = list(dict.fromkeys([*a["limitations"], *p["limitations"]]))
        if p["action"] == "OWNER_EXIT_PENDING":
            a["mode"] = "OWNER_EXIT_PENDING"
        elif a["mode"] not in {"OWNER_EXIT_PENDING", "VERIFIED_DEFAULT", "EVIDENCE_CONFLICT"}:
            if p["action"] == "OWNER_HOLD_EXCEPTION":
                a["mode"] = "OWNER_HOLD_EXCEPTION"
            elif p["action"] == "CRITICAL_REVIEW":
                if a["mode"] not in {"ANALYST_PLAN", "ANALYST_EXIT"}:
                    a["mode"] = "CRITICAL_PROTECTION"
            elif p["level"] >= 2 and a["mode"] in {"NORMAL", "MARKET_REVIEW"}:
                a["mode"] = "PROTECTION_REVIEW"
            elif p["level"] == 1 and a["mode"] == "NORMAL":
                # Preserve the distinction between an actual issuer alert and
                # a structural need for instrument-specific price thresholds.
                a["individual_policy_only"] = (
                    p["action"] == "INDIVIDUAL_POLICY_REVIEW" and not a["limitations"]
                )
                a["mode"] = "ISSUER_REVIEW"
        assessments.append(a)
    return replace(context, assessments=tuple(assessments))
