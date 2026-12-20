"""Private, offline portfolio history. Money is Decimal; absent facts stay absent."""

from __future__ import annotations

import hashlib
import json
import os
from datetime import UTC, datetime, timedelta
from decimal import Decimal, InvalidOperation
from pathlib import Path
from zoneinfo import ZoneInfo

MOSCOW = ZoneInfo("Europe/Moscow")
ZERO = Decimal(0)
VALUE_KEYS = ("total_value_rub", "managed_value_rub", "cash_rub", "bond_value_rub")
LIMITATION = (
    "Изменение стоимости не является доходностью: не отделены пополнения, выводы, "
    "сделки, купоны, НКД, амортизация и прочие корпоративные выплаты."
)


def number(value):
    if value is None or isinstance(value, bool):
        return None
    try:
        result = Decimal(str(value))
        return result if result.is_finite() else None
    except (InvalidOperation, ValueError):
        return None


def timestamp(value):
    result = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
    if result.tzinfo is None:
        raise ValueError("An observation must have a timezone")
    return result


def decode(raw):
    def invalid(_):
        raise ValueError("Non-finite JSON number")

    result = json.loads(raw, parse_float=Decimal, parse_constant=invalid)
    if not isinstance(result, dict):
        raise ValueError("Expected a JSON object")
    return result


def encoded(value):
    return json.dumps(value, ensure_ascii=False, indent=2, default=str).encode("utf-8")


def private_write(path: Path, content: bytes):
    """Never follow a symlink, overwrite a prior artifact or expose a new file."""
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600)
    with os.fdopen(fd, "wb") as stream:
        stream.write(content)


def _first(*values):
    return next((v for v in values if v is not None), None)


def normalize_summary(source):
    """Adapt legacy summaries without guessing missing holdings, ratings or prices."""
    p, risk = source.get("portfolio") or {}, source.get("risk") or {}
    metrics = {key: number(p.get(key)) for key in VALUE_KEYS}
    metrics["bond_share"] = number(
        _first(
            (p.get("allocation_managed") or {}).get("bond_share"),
            p.get("bond_share_managed"),
            p.get("current_bond_share_managed"),
        )
    )
    if metrics["bond_share"] is None and metrics["managed_value_rub"]:
        bonds = metrics["bond_value_rub"]
        metrics["bond_share"] = bonds / metrics["managed_value_rub"] if bonds is not None else None
    metrics["comparable_yield_percent"] = number(
        _first(
            p.get("comparable_bond_yield_percent"), p.get("current_comparable_bond_yield_percent")
        )
    )
    metrics["yield_coverage_share"] = number(p.get("comparable_yield_coverage_share"))
    rows = source.get("decisions") or source.get("bond_positions") or []
    assets_raw = (source.get("asset_dynamics") or {}).get("assets") or []
    assets = {}
    for row in assets_raw or rows:
        ticker = str(row.get("ticker") or row.get("isin") or "")
        if not ticker:
            continue
        assets[ticker] = {
            "ticker": ticker,
            "tradable": row.get("tradable", True),
            "isin": row.get("isin"),
            "name": row.get("name") or row.get("issuer") or row.get("emitter_name") or ticker,
            "instrument_type": row.get("instrument_type") or ("BOND" if not assets_raw else None),
            "quantity": number(_first(row.get("quantity"), row.get("available_units"))),
            "market_value_rub": number(row.get("market_value_rub")),
            "current_price": number(row.get("current_price")),
            "current_price_unit": row.get("current_price_unit"),
        }
    # Full coverage is evidence-based, not inferred from the existence of an array.
    bonds = metrics["bond_value_rub"]
    covered_bonds = sum((number(x.get("market_value_rub")) or ZERO for x in rows), ZERO)
    bonds_complete = (
        bool(rows) and bonds is not None and abs(covered_bonds - bonds) <= Decimal("0.01")
    )
    assets_value = sum((a["market_value_rub"] or ZERO for a in assets.values()), ZERO)
    total, cash = metrics["total_value_rub"], metrics["cash_rub"]
    all_complete = (
        bool(assets_raw)
        and total is not None
        and cash is not None
        and abs(assets_value + cash - total) <= Decimal("0.01")
    )
    risk_complete = bonds_complete and all(
        number(r.get("stress_loss_fraction")) is not None
        and ZERO <= number(r["stress_loss_fraction"]) <= 1
        and r.get("broad_rating_band") not in (None, "UNKNOWN", "UNAVAILABLE", "UNRATED")
        for r in rows
    )
    explicit_gap = number(risk.get("source_gap_value_rub"))
    if explicit_gap is not None and explicit_gap > Decimal("0.01"):
        risk_complete = False
    stress = None
    if risk_complete:
        stress = sum(
            (number(r["market_value_rub"]) * number(r["stress_loss_fraction"]) for r in rows), ZERO
        )
    elif not rows:
        coverage = number(
            _first(
                risk.get("rating_evidence_coverage_share"),
                risk.get("stress_calculation_coverage_share"),
            )
        )
        if coverage is not None and coverage >= Decimal("0.999999999") and not explicit_gap:
            stress = number(
                _first(
                    risk.get("conservative_credit_stress_loss_rub_derived"),
                    risk.get("credit_stress_loss_rub_derived_covered"),
                )
            )
            risk_complete = stress is not None
    metrics["credit_stress_rub"] = stress
    metrics["credit_stress_share"] = stress / bonds if stress is not None and bonds else None
    return {
        "observed_at": _first(source.get("observed_at"), source.get("portfolio_as_of")),
        "metrics": metrics,
        "assets": assets,
        "coverage": {
            "all_assets": all_complete,
            "bonds": bonds_complete,
            "credit_stress": risk_complete,
        },
        "source": source,
    }


def load_history(root: Path):
    """Ignore incomplete/failed runs even when a summary was left behind."""
    points = []
    for path in sorted(root.glob("*/summary.json")):
        try:
            raw, run = decode(path.read_bytes()), decode((path.parent / "run.json").read_bytes())
            if raw.get("status") != "success" or run.get("status") != "success":
                continue
            point = normalize_summary(raw)
            timestamp(point["observed_at"])
            points.append(point)
        except (OSError, ValueError, TypeError, KeyError, AttributeError):
            continue
    return sorted(points, key=lambda p: timestamp(p["observed_at"]))


def _managed_assets(point):
    return {
        key: asset
        for key, asset in point["assets"].items()
        if asset.get("tradable", True) is True and asset.get("instrument_type") != "FOREIGN_STOCK"
    }


def compare_snapshots(current, baseline):
    if baseline is None:
        return {"available": False}
    result = {
        "available": True,
        "baseline_observed_at": baseline["observed_at"],
        "limitation": LIMITATION,
        "metrics": {},
    }
    for key, value in current["metrics"].items():
        before = baseline["metrics"].get(key)
        delta = value - before if value is not None and before is not None else None
        result["metrics"][key] = {"current": value, "baseline": before, "delta": delta}
    previous, present = _managed_assets(baseline), _managed_assets(current)
    changes = []
    for key in sorted(previous.keys() & present.keys()):
        a, b = present[key], previous[key]
        row = {"ticker": key, "name": a["name"], "current_price_unit": a["current_price_unit"]}
        for metric in ("market_value_rub", "quantity", "current_price"):
            comparable = a[metric] is not None and b[metric] is not None
            if metric == "current_price":
                comparable &= (
                    bool(a["current_price_unit"])
                    and a["current_price_unit"] == b["current_price_unit"]
                )
            row[metric + "_change"] = a[metric] - b[metric] if comparable else None
        if a["current_price_unit"] == "PERCENT_OF_FACE":
            row["price_change_limitation"] = (
                "Разница котировок в процентах номинала; сопоставимость номинала и "
                "амортизация не проверены. Не интерпретировать как доходность."
            )
        changes.append(row)

    def covered(asset):
        scope = "bonds" if asset["instrument_type"] == "BOND" else "all_assets"
        return all(p["coverage"][scope] or p["coverage"]["all_assets"] for p in (current, baseline))

    result["asset_changes"] = {
        "largest_positive": sorted(
            (x for x in changes if (x["market_value_rub_change"] or ZERO) > 0),
            key=lambda x: -x["market_value_rub_change"],
        )[:5],
        "largest_negative": sorted(
            (x for x in changes if (x["market_value_rub_change"] or ZERO) < 0),
            key=lambda x: x["market_value_rub_change"],
        )[:5],
        "quantity_changes": [x for x in changes if x["quantity_change"] not in (None, ZERO)],
        "added": sorted(
            k for k in present.keys() - baseline["assets"].keys() if covered(present[k])
        ),
        "removed": sorted(
            k for k in previous.keys() - current["assets"].keys() if covered(previous[k])
        ),
        "coverage_complete": current["coverage"]["all_assets"]
        and baseline["coverage"]["all_assets"],
    }
    return result


def comparisons(current, history):
    observed = timestamp(current["observed_at"])
    previous = sorted(
        (p for p in history if timestamp(p["observed_at"]) < observed),
        key=lambda p: timestamp(p["observed_at"]),
    )
    cutoff = observed.astimezone(MOSCOW).date() - timedelta(days=7)
    week = [p for p in previous if timestamp(p["observed_at"]).astimezone(MOSCOW).date() <= cutoff]
    return {
        "DoD": compare_snapshots(current, previous[-1] if previous else None),
        "WoW": compare_snapshots(current, week[-1] if week else None),
    }


def _validate(source, now, max_age):
    secret_keys = {
        "access_token",
        "refresh_token",
        "trade_token",
        "password",
        "authorization",
        "api_key",
        "headers",
        "account_number",
        "bank_account",
        "token",
        "secret",
        "bcs_trade_token",
    }

    def check(value):
        if isinstance(value, dict):
            if secret_keys & {str(k).lower() for k in value}:
                raise ValueError("Sensitive fields are not allowed in portfolio history")
            for item in value.values():
                check(item)
        elif isinstance(value, list):
            for item in value:
                check(item)

    check(source)
    point = normalize_summary(source)
    age = now - timestamp(point["observed_at"])
    if age < -timedelta(minutes=5) or age > max_age:
        raise ValueError("Portfolio observation is stale or in the future")
    m = point["metrics"]
    if any(m[k] is None or m[k] < 0 for k in VALUE_KEYS) or not m["managed_value_rub"]:
        raise ValueError("Required portfolio values are missing or invalid")
    if (
        m["total_value_rub"] < m["managed_value_rub"]
        or m["managed_value_rub"] < m["cash_rub"] + m["bond_value_rub"]
    ):
        raise ValueError("Portfolio values are inconsistent")
    if not point["assets"]:
        raise ValueError("Portfolio holdings are empty")
    if m["bond_value_rub"] > 0 and m["credit_stress_rub"] is None:
        raise ValueError("Critical bond risk coverage is incomplete")
    return point


def archive_input(path: Path, root: Path, *, now, report_md, decision=None):
    """Verify daily provenance under a lock. Offline retries cannot add a second point."""
    from .daily_capture import read_verified_capture
    from .decision_journal import SENSITIVE, validate_note, verified_decision
    from .local_state import state_lock

    daily = path.resolve().is_relative_to((root / "captures").resolve())
    if not daily:
        if decision is not None or "captures" in path.parts:
            raise ValueError("A daily decision requires its original capture")
        # A failed daily run may contain a well-formed diagnostic body.
        metadata = path.parent / "run.json"
        if metadata.is_file() and decode(metadata.read_bytes()).get("status") != "success":
            raise ValueError("Not an accepted source")
        raw = path.read_bytes()
        if "paper" in decode(raw):
            raise ValueError("Daily evidence must be verified before publication")
        return record_recommendation(raw, root, now=now, report_md=report_md)

    with state_lock(root / "captures" / ".archive.lock"):
        raw = read_verified_capture(path)
        digest = hashlib.sha256(raw).hexdigest()
        for manifest in root.glob("*/run.json"):
            if manifest.is_symlink() or manifest.parent.is_symlink():
                continue
            previous = decode(manifest.read_bytes())
            if (
                previous.get("status") == "success"
                and previous.get("recommendation_sha256") == digest
            ):
                archived = (manifest.parent / "recommendation.json").read_bytes()
                if archived != raw:
                    raise ValueError("Incomplete prior publication")
                if (
                    "decision_sha256" in previous
                    or decode(raw).get("paper", {}).get("mode") == "research_only"
                ):
                    verified_decision(manifest.parent, previous)
                return {
                    "status": "success",
                    "directory": str(manifest.parent),
                    "recommendation_sha256": digest,
                    "already_archived": True,
                }
        data = decode(raw)
        if not report_md.strip() or SENSITIVE.search(report_md):
            raise ValueError("A private, redacted decision memo is required")
        note = None
        if (data.get("paper") or {}).get("mode") == "research_only":
            if not decision or decision.is_symlink() or decision.stat().st_size > 65536:
                raise ValueError("Missing or invalid decision")
            today = timestamp(data["portfolio_as_of"]).astimezone(MOSCOW).date()
            note = validate_note(decode(decision.read_bytes()), data["paper"], today)
        return record_recommendation(raw, root, now=now, report_md=report_md, note=note)


def record_recommendation(
    raw: bytes,
    output_root: Path,
    *,
    now: datetime | None = None,
    report_md: str = "",
    max_age: timedelta = timedelta(hours=2),
    note: dict | None = None,
):
    """Archive already-fetched recommendation bytes; never imports broker/executor code."""
    from .charts import render_series

    now = now or datetime.now(UTC)
    timestamp(now.isoformat())
    output_root = output_root.resolve()
    output_root.mkdir(parents=True, exist_ok=True, mode=0o700)
    directory = output_root / now.astimezone(MOSCOW).strftime("%Y-%m-%dT%H-%M-%S.%f%z")
    directory.mkdir(mode=0o700)
    run = {"status": "failed", "started_at": now.isoformat(), "files": {}}
    try:
        source = decode(raw)
        point = _validate(source, now, max_age)
        prior = load_history(output_root)
        diff = comparisons(point, prior)
        # Retain only the analytical payload; never recursively coerce identifiers.
        summary = {
            k: v
            for k, v in source.items()
            if k not in ("account_ref", "bcs_trade_checks", "trade_gate")
        }
        summary.update(
            schema_version=4,
            status="success",
            observed_at=point["observed_at"],
            local_timezone="Europe/Moscow",
            normalized=point["metrics"],
            coverage=point["coverage"],
            comparisons=diff,
        )
        issuers = {}
        for decision in source.get("decisions", []):
            issuer = str(
                decision.get("emitter_id")
                or decision.get("emitter_name")
                or decision.get("isin")
                or decision.get("ticker")
            )
            item = issuers.setdefault(
                issuer,
                {
                    "issuer_id": issuer,
                    "name": decision.get("emitter_name") or issuer,
                    "market_value_rub": ZERO,
                    "tickers": [],
                },
            )
            item["market_value_rub"] += number(decision.get("market_value_rub")) or ZERO
            item["tickers"].append(str(decision.get("ticker") or decision.get("isin")))
        ordered = sorted(issuers.values(), key=lambda item: -item["market_value_rub"])
        for item in ordered:
            item["share_of_bonds"] = (
                item["market_value_rub"] / point["metrics"]["bond_value_rub"]
                if point["metrics"]["bond_value_rub"]
                else None
            )
        summary["concentration"] = {
            "bond_issuers": ordered,
            "largest_bond_issuer_share": ordered[0]["share_of_bonds"] if ordered else None,
            "top_three_bond_issuers_share": sum(
                (x["share_of_bonds"] or ZERO for x in ordered[:3]), ZERO
            )
            if ordered
            else None,
        }
        summary["largest_positions"] = sorted(
            _managed_assets(point).values(),
            key=lambda item: (-(item["market_value_rub"] or ZERO), item["ticker"]),
        )[:10]
        summary["risk"] = {
            "conservative_credit_stress_loss_rub_derived": point["metrics"]["credit_stress_rub"],
            "rating_evidence_coverage_share": "1" if point["coverage"]["credit_stress"] else None,
            "note": "Сценарий потерь, не вероятность дефолта; пробелы в данных не соединяются.",
        }
        private_write(directory / "recommendation.json", raw)
        if (directory / "recommendation.json").read_bytes() != raw:
            raise OSError("Snapshot readback failed")
        charts = render_series([*prior, point], directory, diff)
        if report_md:
            private_write(directory / "report.md", report_md.encode("utf-8"))
        private_write(directory / "summary.json", encoded(summary))
        if note is not None:
            from .decision_journal import save_decision

            run["decision_sha256"] = save_decision(
                directory, source, hashlib.sha256(raw).hexdigest(), note
            )
        run.update(
            status="success",
            observed_at=point["observed_at"],
            checks={"json_valid": True, "fresh_portfolio": True, "nonempty_holdings": True},
            recommendation_sha256=hashlib.sha256(raw).hexdigest(),
            source_times=source.get("sources", {}),
            coverage=point["coverage"],
            limitations=source.get("data_failures", []),
            comparisons=diff,
            files={
                "recommendation": str(directory / "recommendation.json"),
                "summary": str(directory / "summary.json"),
                **charts,
            },
        )
        if report_md:
            run["files"]["report"] = str(directory / "report.md")
        if note is not None:
            run["files"]["decision"] = str(directory / "decision.json")
    except (ValueError, TypeError, KeyError, OSError, AttributeError) as error:
        # Exception text may include source data; persist only an error class.
        run["error_type"] = type(error).__name__
        private_write(
            directory / "error.md",
            "Снимок не сохранён как успешный: проверьте полноту и актуальность данных.\n".encode(),
        )
    run["finished_at"] = datetime.now(UTC).isoformat()
    private_write(directory / "run.json", encoded(run))
    return {**run, "directory": str(directory)}
