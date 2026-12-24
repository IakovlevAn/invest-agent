"""Offline evidence filter for research. No network, portfolio mutations or orders.

An analyst observation requires FIELDS and may carry channels and an event_id.
Dates are ISO calendar dates in Moscow. The analyst sets impact=negative for
a material adverse event. Verification and transmission channels are supplied
by the analyst, never inferred from text.
"""

from __future__ import annotations

import re
from datetime import date, datetime, timedelta
from urllib.parse import urlsplit
from zoneinfo import ZoneInfo

from .channel_watch import CHANNELS
from .decision_journal import SENSITIVE

MOSCOW = ZoneInfo("Europe/Moscow")
FIELDS = {
    "scope",
    "target",
    "status",
    "impact",
    "summary",
    "source_url",
    "event_date",
    "checked_on",
    "valid_until",
}
OPTIONAL_FIELDS = {"channels", "event_id"}
RISK_CHANNELS = frozenset(
    {
        "war",
        "sanctions",
        "payments",
        "fx",
        "exports",
        "imports",
        "logistics",
        "refinancing",
        "key_rate",
        "fiscal",
        "inflation",
        "demand",
        "commodity",
    }
)
ISIN = re.compile(r"(?<!\w)[A-Z]{2}[A-Z0-9]{9}[0-9](?!\w)")
FACTS = {
    "payment_default": "Подтверждена невыплата",
    "deterioration": "Подтверждено ухудшение кредитного качества",
    "liquidity_pressure": "Подтверждено давление на ликвидность",
    "conflict": "Первичные источники расходятся",
    "industry_pressure": "Подтверждено давление на отрасль",
    "rate_pressure": "Подтверждено влияние процентных ставок",
    "resilience": "Подтверждены факторы устойчивости",
}
RATINGS = {
    "RATING_DOWNGRADE": "Понижение рейтинга",
    "RATING_WATCH": "Проверить прогноз или наблюдение агентства",
    "RATING_WITHDRAWN": "Проверить причину отзыва рейтинга",
}


def _day(value):
    if not isinstance(value, str) or not re.fullmatch(r"\d{4}-\d{2}-\d{2}", value):
        raise ValueError("Invalid observation date")
    return date.fromisoformat(value)


def _stamp(value):
    stamp = datetime.fromisoformat(value)
    if stamp.utcoffset() is None:
        raise ValueError("Missing timezone")
    return stamp.astimezone(MOSCOW)


def _valid_link(value):
    if not isinstance(value, str) or len(value) > 1024 or re.search(r"[\s\\]", value):
        return False
    try:
        url = urlsplit(value)
        if (
            url.scheme != "https"
            or not url.hostname
            or "." not in url.hostname
            or url.username is not None
            or url.password is not None
            or url.port
            or url.fragment
            or SENSITIVE.search(url.path)
        ):
            return False
    except ValueError:
        return False
    # Allow the public identifiers used in regulatory disclosures, not arbitrary
    # signed queries or broker links.
    return not url.query or bool(
        re.fullmatch(r"(?:id|EventId|file|Fileid|code)=[\w.-]+", url.query, re.I)
    )


def _positive_id(value):
    return type(value) is int and value > 0


def _label(value, limit):
    return (
        isinstance(value, str)
        and 0 < len(value) <= limit
        and value == value.strip()
        and value.isprintable()
        and not SENSITIVE.search(value)
    )


def _observation(row, today):
    if not isinstance(row, dict) or not FIELDS <= row.keys() <= FIELDS | OPTIONAL_FIELDS:
        raise ValueError("Invalid event fields")
    channels = row.get("channels", [])
    if not isinstance(channels, list) or any(
        not isinstance(item, str) or item not in RISK_CHANNELS for item in channels
    ):
        raise ValueError("Invalid risk channels")
    if "event_id" in row and (
        not _label(row["event_id"], 128) or not re.fullmatch(r"[\w.:-]+", row["event_id"])
    ):
        raise ValueError("Invalid event identity")
    scope, target = row["scope"], row["target"]
    if not (
        (scope == "issuer" and _positive_id(target))
        or (scope == "isin" and isinstance(target, str) and ISIN.fullmatch(target))
        or (scope in ("sector", "group") and _label(target, 120))
        or (scope == "macro" and target == "market")
    ):
        raise ValueError("Invalid event scope or target")
    if (
        row["status"] not in ("verified", "unverified")
        or row["impact"] not in ("negative", "neutral", "positive")
        or not _label(row["summary"], 500)
        or not _valid_link(row["source_url"])
    ):
        raise ValueError("Invalid event metadata")
    host = urlsplit(row["source_url"]).hostname.rstrip(".")
    if row["status"] == "verified" and re.search(r"(?:^|\.)(?:t\.me|telegram\.me)$", host):
        raise ValueError("A channel post cannot certify an event")
    event, checked, valid = (_day(row[key]) for key in ("event_date", "checked_on", "valid_until"))
    if not event <= checked <= valid or (valid - checked).days > 30:
        raise ValueError("Invalid observation window")
    return checked <= today <= valid


def _priority(row):
    # A reassuring publication cannot remove a block or resolve a pending check.
    severity = 1 if row["status"] == "unverified" else 2 if row["impact"] == "negative" else 0
    return (
        severity,
        row["checked_on"],
        row["event_date"],
        row["valid_until"],
        row["source_url"],
        row["summary"],
        row["impact"],
        row["target"],
        tuple(row.get("channels", ())),
    )


def _observations(rows, as_of):
    """Collapse repeat coverage for the same target, never across different scopes."""
    groups = {}
    for row in rows:
        if not _observation(row, as_of):
            continue
        item = dict(row)
        if "channels" in item:
            item["channels"] = sorted(set(item["channels"]))
        if "event_id" not in item:
            yield {"origin": "observation", **item}
            continue
        target = item["target"].casefold() if item["scope"] == "group" else item["target"]
        key = item["scope"], target, item["event_id"]
        # A duplicate link may itself carry a correction; keep the dated versions.
        groups.setdefault(key, {})[_priority(item)] = item

    for key in sorted(groups):
        reports = [groups[key][k] for k in sorted(groups[key], reverse=True)]
        primary = reports[0]
        factor_set = {
            channel
            for r in reports
            if (r["status"], r["impact"]) == (primary["status"], primary["impact"])
            for channel in r.get("channels", ())
        }
        watching = {
            channel
            for r in reports
            if r["status"] == "unverified"
            for channel in r.get("channels", ())
        }
        if primary["status"] == "verified" and primary["impact"] == "negative":
            watching -= factor_set
        yield {
            "origin": "observation",
            **primary,
            "channels": sorted(factor_set),
            "watch_channels": sorted(watching),
            "source_urls": sorted({r["source_url"] for r in reports}),
            **({"reports": reports} if len(reports) > 1 else {}),
        }


def _reviews(source, issuers, as_of):
    """Prefer scoped review facts. The same record can occur in two places."""
    context = source.get("risk_context") or {}
    rows = list(context.get("assessments") or ())
    rows.extend(source.get("new_bond_candidates") or ())
    rows.extend(
        d["contextual_review"] for d in source.get("decisions") or () if d.get("contextual_review")
    )
    for row in rows:
        isin = row.get("isin")
        if not isin:
            continue
        scope, target = ("issuer", issuers[isin]) if isin in issuers else ("isin", isin)
        for fact in row.get("facts") or ():
            kind = fact.get("kind")
            if kind not in FACTS or fact.get("isin") != isin or fact.get("status") != "verified":
                continue
            observation = {
                "scope": scope,
                "target": target,
                "status": "verified",
                "impact": "positive" if kind == "resilience" else "negative",
                "summary": FACTS[kind],
                **{
                    k: fact.get(k)
                    for k in ("event_date", "checked_on", "valid_until", "source_url")
                },
            }
            if kind == "rate_pressure":
                observation.update(scope="macro", target="market")
            elif kind == "industry_pressure":
                observation.update(scope="sector", target=isin)
            elif kind == "conflict":
                observation.update(status="unverified", impact="neutral")
            try:
                if _observation(observation, as_of):
                    yield {"origin": "risk_context", "kind": kind, **observation}
            except ValueError:
                yield "Не удалось проверить источник или срок заключения"
        for event in row.get("rating_events") or ():
            code = event.get("code")
            if code not in RATINGS or event.get("scope") not in ("ISSUE", "ISSUER"):
                continue
            try:
                released = _day(event["release_date"])
            except (KeyError, ValueError):
                yield "Не удалось проверить дату рейтингового события"
                continue
            if not 0 <= (as_of - released).days <= 30:
                continue
            issue = event["scope"] == "ISSUE"
            if issue and event.get("isin") != isin:
                continue
            link = event.get("release_url")
            yield {
                "origin": "rating",
                "kind": code,
                "summary": RATINGS[code],
                "agency": event.get("agency"),
                "object_id": event.get("object_id"),
                "scope": "isin" if issue else scope,
                "target": isin if issue else target,
                "event_date": released.isoformat(),
                "checked_on": released.isoformat(),
                "valid_until": (released + timedelta(days=30)).isoformat(),
                "status": "verified",
                "impact": "negative" if code == "RATING_DOWNGRADE" else "neutral",
                "source_url": link if _valid_link(link) else None,
            }


def _channels(public, issuers, as_of):
    checks = {row.get("channel"): row.get("status") for row in public.get("checks") or ()}
    for channel in CHANNELS:
        if checks.get(channel) != "OK":
            yield f"@{channel} недоступен или проверен не полностью"
    for key in ("new_signals", "recent_signals"):
        for post in public.get(key) or ():
            channel = post.get("channel")
            if channel not in CHANNELS or post.get("status") != "UNVERIFIED_IDEA":
                continue
            url = post.get("url")
            if not isinstance(url, str) or not re.fullmatch(rf"https://t\.me/{channel}/\d+", url):
                continue
            try:
                posted, seen = _stamp(post["posted_at"]), _stamp(post["observed_at"])
            except (KeyError, TypeError, ValueError):
                continue
            if posted > seen or seen.date() > as_of or (as_of - posted.date()).days > 7:
                continue
            # A post cannot set its own verification status, effect or reason.
            # Add literal ISINs to the monitor's matches, never fuzzy name matches.
            matches = {s for s in post.get("matched_isins") or () if isinstance(s, str)}
            if isinstance(post.get("text"), str):
                matches.update(ISIN.findall(post["text"][:6000].upper()))
            if not matches and post.get("scope") == "MARKET_OR_SECTOR":
                yield f"@{channel} опубликовал рыночный сигнал для проверки"
            for isin in sorted(matches):
                yield {
                    "origin": channel,
                    "summary": f"Проверить публикацию @{channel}",
                    "scope": "issuer" if isin in issuers else "isin",
                    "target": issuers.get(isin, isin),
                    "source_url": url,
                    "status": "unverified",
                    "impact": "neutral",
                    "event_date": posted.date().isoformat(),
                    "checked_on": seen.date().isoformat(),
                    "valid_until": (posted.date() + timedelta(days=7)).isoformat(),
                }


def events_for(source: dict, candidates: list[dict], *, as_of: date, observations=()) -> dict:
    """Only add restrictions. Never interpret a clear screen as permission to buy."""
    if type(as_of) is not date:
        raise ValueError("Expected a Moscow calendar date")
    issuers = {
        row["isin"]: row["emitter_id"]
        for key in ("decisions", "new_bond_candidates")
        for row in source.get(key) or ()
        if row.get("isin") and _positive_id(row.get("emitter_id"))
    }
    targets = {}
    for row in candidates:
        isin = row["isin"]
        if _positive_id(row.get("issuer_id")):
            issuers[isin] = row["issuer_id"]
        targets.setdefault(("isin", isin), set()).add(isin)
        if isin in issuers:
            targets.setdefault(("issuer", issuers[isin]), set()).add(isin)
        group = row.get("group")
        if isinstance(group, str) and group.strip():
            targets.setdefault(("group", group.strip().casefold()), set()).add(isin)
        sector = row.get("sector")
        if isinstance(sector, str) and sector:
            targets.setdefault(("sector", sector), set()).add(isin)

    events = [
        *_reviews(source, issuers, as_of),
        *_channels(source.get("public_signals") or {}, issuers, as_of),
        *_observations(observations, as_of),
    ]

    excluded, pending, flags, evidence = {}, {}, [], []
    active, watch, per_candidate = set(), set(), {}
    seen = set()
    for event in events:
        if isinstance(event, str):
            flags.append(event)
            continue
        scope, target = event["scope"], event["target"]
        if scope == "group":
            target = target.casefold()
        matched = sorted(targets.get((scope, target), ()))
        if not matched and scope not in ("sector", "macro"):
            continue
        identity = (
            scope,
            target,
            event["event_date"],
            event["source_url"],
            event["impact"],
            event["status"],
            event["summary"],
            event.get("agency"),
            event.get("object_id"),
            event.get("event_id"),
            tuple(event.get("channels", ())),
        )
        if identity in seen:
            continue
        seen.add(identity)
        factors = event.get("channels", ())
        watch.update(event.get("watch_channels", ()))
        if event["status"] == "unverified":
            watch.update(factors)
        elif factors and event["status"] == "verified" and event["impact"] == "negative":
            if scope == "macro":
                active.update(factors)
            else:
                for isin in matched:
                    per_candidate.setdefault(isin, set()).update(factors)
        effect = "context"
        if scope in ("sector", "macro"):
            effect = "flag"
            flags.append(f"{target} · {event['summary']}")
        elif event["status"] == "unverified" or event.get("kind") in (
            "RATING_WATCH",
            "RATING_WITHDRAWN",
        ):
            effect = "pending"
        elif event["impact"] == "negative":
            effect = "excluded"
        if effect in ("excluded", "pending"):
            output = excluded if effect == "excluded" else pending
            for isin in matched:
                reason = f"{event['event_date']} · {event['summary']}"
                if reason not in output.setdefault(isin, []):
                    output[isin].append(reason)
        evidence.append({**event, "matched_isins": matched, "effect": effect})
    return {
        "excluded": excluded,
        "pending": {isin: reasons for isin, reasons in pending.items() if isin not in excluded},
        "portfolio_flags": list(dict.fromkeys(flags)),
        "evidence": evidence,
        "active_channels": sorted(active),
        "watch_channels": sorted(watch),
        "candidate_channels": {isin: sorted(per_candidate[isin]) for isin in sorted(per_candidate)},
    }
