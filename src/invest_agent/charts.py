"""Self-contained SVG small multiples, rendered from successful local history only."""

from __future__ import annotations

from datetime import date, timedelta
from decimal import Decimal
from html import escape
from pathlib import Path

from .history import LIMITATION, MOSCOW, number, private_write, timestamp

COLORS = ("#155eef", "#a543ba")


def _managed(asset):
    # Older snapshots lack the explicit broker flag. Foreign stocks remain
    # excluded on those dates too.
    return asset.get("tradable", True) is True and asset.get("instrument_type") in {
        "BOND",
        "STOCK",
        "FUND",
    }


def daily_points(points):
    """Latest observation per Moscow date, with explicit calendar gaps."""
    daily = {}
    for point in sorted(points, key=lambda p: timestamp(p["observed_at"])):
        day = timestamp(point["observed_at"]).astimezone(MOSCOW).date()
        daily[day] = point
    if not daily:
        return []
    end = max(daily)
    start = max(min(daily), end - timedelta(days=29))
    return [
        (start + timedelta(days=i), daily.get(start + timedelta(days=i)))
        for i in range((end - start).days + 1)
    ]


def _text(x, y, text, *, size=14, color="#475467", extra=""):
    return (
        f'<text x="{x}" y="{y}" font-size="{size}" fill="{color}" {extra}>'
        f"{escape(str(text))}</text>"
    )


def _format(value, percent=False):
    if value is None:
        return "нет данных"
    places = 2 if percent else 0
    return f"{value:,.{places}f}".replace(",", " ").replace(".", ",") + (" %" if percent else " ₽")


def _panel(
    daily, series, title, *, width=1000, height=370, percent=False, markers=None, subtitle=""
):
    """Every series owns a label; polylines stop at every missing observation."""
    left, right, top, bottom = 105, width - 42, 110, height - 67
    out = [
        '<rect width="100%" height="100%" fill="#ffffff"/>',
        _text(25, 31, title, size=21, color="#101828"),
        _text(25, 54, subtitle, size=12),
    ]
    present = [v for _, values in series for v in values if v is not None]
    if not present:
        out.append(_text(25, 130, "Нет сопоставимых наблюдений", size=18))
        return "".join(out)
    lo, hi = min(present), max(present)
    span = hi - lo or max(abs(hi) * Decimal("0.1"), Decimal(1))
    lo, hi = max(Decimal(0), lo - span * Decimal("0.16")), hi + span * Decimal("0.16")
    if lo == hi:
        hi = lo + 1

    def x(index):
        return left + (right - left) * index / max(1, len(daily) - 1)

    def y(value):
        return bottom - float((value - lo) / (hi - lo)) * (bottom - top)

    for i in range(4):
        value = lo + (hi - lo) * Decimal(i) / 3
        py = y(value)
        out.append(f'<line x1="{left}" x2="{right}" y1="{py:.1f}" y2="{py:.1f}" stroke="#e4e7ec"/>')
        out.append(
            _text(
                left - 12,
                round(py + 5, 1),
                _format(value, percent),
                size=12,
                extra='text-anchor="end"',
            )
        )
    every = max(1, (len(daily) + 5) // 6)
    indices = sorted(set(range(0, len(daily), every)) | {len(daily) - 1})
    for index in indices:
        out.append(
            _text(
                round(x(index), 1),
                bottom + 28,
                daily[index][0].strftime("%d.%m"),
                size=12,
                extra='text-anchor="middle"',
            )
        )
    out.append(_text(left, height - 13, "Дата наблюдения · Москва", size=11))
    for i, (label, values) in enumerate(series):
        color = COLORS[i % len(COLORS)]
        out.append(
            _text(
                25 + i * width / max(len(series), 1),
                80,
                f"{label}: {_format(values[-1], percent)}",
                size=14,
                color=color,
            )
        )
        segment = []

        def flush(segment, label, color):
            if len(segment) > 1:
                out.append(
                    f'<polyline data-series="{escape(label)}" points="{" ".join(segment)}" '
                    f'fill="none" stroke="{color}" stroke-width="2.5"/>'
                )
            segment.clear()

        for j, value in enumerate(values):
            if value is None:
                flush(segment, label, color)
                continue
            px, py = x(j), y(value)
            segment.append(f"{px:.1f},{py:.1f}")
            out.append(
                f'<circle cx="{px:.1f}" cy="{py:.1f}" r="3.8" fill="{color}">'
                f"<title>{daily[j][0].isoformat()} · {escape(label)} · "
                f"{_format(value, percent)}</title></circle>"
            )
        flush(segment, label, color)
    for day, labels in (markers or {}).items():
        for index, (plot_day, _) in enumerate(daily):
            if plot_day == day:
                px = x(index)
                out.append(
                    f'<line x1="{px:.1f}" x2="{px:.1f}" y1="{top - 5}" y2="{bottom}" '
                    'stroke="#667085" stroke-dasharray="3 5" opacity="0.45"/>'
                )
                out.append(
                    _text(
                        round(px, 1),
                        top - 12,
                        "/".join(labels),
                        size=11,
                        extra='text-anchor="middle"',
                    )
                )
    return "".join(out)


def _svg(body, title, width, height):
    return (
        f'<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 {width} {height}" '
        f'width="{width}" height="{height}" role="img" '
        'style="font-family:Arial,Helvetica,sans-serif">'
        f"<title>{escape(title)}</title>"
        '<rect width="100%" height="100%" fill="#f5f7fb"/>'
        f"{body}</svg>"
    ).encode()


def _snapshot_series(points, directory: Path, comparisons=None):
    """Return absolute artifact paths; the caller supplies validated successful points."""
    daily = daily_points(points)
    if not daily:
        raise ValueError("No successful history to plot")
    comparisons = comparisons or {}
    current = daily[-1][1]
    marker_dates = {daily[-1][0]: ["Сейчас"]}
    references = []
    for name in ("DoD", "WoW"):
        baseline = comparisons.get(name, {}).get("baseline_observed_at")
        if baseline:
            when = timestamp(baseline).astimezone(MOSCOW)
            marker_dates.setdefault(when.date(), []).append(name)
            references.append(f"{name}: {when:%d.%m %H:%M}")
        else:
            references.append(f"{name}: нет точки сравнения")
    reference_label = " · ".join(references)
    files = {}
    charts = [
        (
            "portfolio-dynamics",
            "Стоимость портфеля",
            [("Портфель", "managed_value_rub")],
            False,
        ),
        ("cash", "Свободные рубли", [("Кэш", "cash_rub")], False),
        ("bonds", "Облигации · рыночная стоимость", [("Облигации", "bond_value_rub")], False),
        ("bond-share", "Доля облигаций в управляемом портфеле", [("Доля", "bond_share")], True),
        (
            "credit-stress",
            "Кредитный стресс · модель потерь",
            [("Стресс", "credit_stress_rub")],
            False,
        ),
        (
            "credit-stress-share",
            "Кредитный стресс · доля облигаций",
            [("Стресс", "credit_stress_share")],
            True,
        ),
    ]
    for name, title, fields, percent in charts:
        series = []
        for label, key in fields:
            values = [None if point is None else point["metrics"].get(key) for _, point in daily]
            if percent:
                values = [value * 100 if value is not None else None for value in values]
            series.append((label, values))
        body = _panel(
            daily,
            series,
            title,
            percent=percent,
            markers=marker_dates,
            subtitle="Разрыв = нет сопоставимого наблюдения. " + reference_label,
        )
        path = directory / f"{name}.svg"
        private_write(path, _svg(body, title, 1000, 370))
        files[name] = str(path.resolve())

    largest = sorted(
        (
            asset
            for asset in current["assets"].values()
            if asset["market_value_rub"] is not None and _managed(asset)
        ),
        key=lambda a: (-a["market_value_rub"], a["ticker"]),
    )[:8]
    asset_files, panels = [], []
    for index, asset in enumerate(largest):
        ticker = asset["ticker"]
        values = []
        for _, point in daily:
            row = point["assets"].get(ticker) if point else None
            values.append(row["market_value_rub"] if row and _managed(row) else None)
        title = str(asset["name"])
        series = [(ticker, values)]
        # One full-size chart per asset for small screens and detailed inspection.
        path = directory / f"asset-{index + 1:02d}.svg"
        private_write(
            path,
            _svg(
                _panel(
                    daily,
                    series,
                    title,
                    markers=marker_dates,
                    subtitle="Рыночная стоимость позиции · собственная шкала",
                ),
                title,
                1000,
                370,
            ),
        )
        asset_files.append(str(path.resolve()))
        panel = _panel(
            daily,
            series,
            title[:38],
            width=600,
            height=320,
            markers=marker_dates,
            subtitle="Рыночная стоимость · собственная шкала",
        )
        panels.append(f'<g transform="translate({index % 2 * 600},{index // 2 * 320})">{panel}</g>')
    assets_path = directory / "assets.svg"
    private_write(
        assets_path,
        _svg(
            "".join(panels),
            "Крупнейшие позиции · независимые шкалы",
            1200,
            max(320, (len(largest) + 1) // 2 * 320),
        ),
    )
    files["assets"] = str(assets_path.resolve())
    files["asset_charts"] = asset_files
    days_present = sum(p is not None for _, p in daily)
    note = (
        f"История: {days_present} успешных дат за {len(daily)} календарных дней. "
        "Одна последняя точка на дату; пропуски не соединяются. "
    )
    if len(daily) < 30:
        note += "Для 30-дневного тренда история пока короткая. "
    note += "Если DoD совпадает с текущей датой, его более раннее время указано отдельно."
    cards = []
    for key, title, _, _ in charts:
        cards.append(f'<figure><img src="{key}.svg" alt="{escape(title)}" loading="lazy"></figure>')
    cards.append("<h2>Крупнейшие текущие активы · независимые шкалы</h2>")
    cards.extend(
        f'<figure><img src="{Path(path).name}" alt="{escape(str(asset["name"]))}" '
        'loading="lazy"></figure>'
        for path, asset in zip(asset_files, largest, strict=True)
    )
    html = (
        '<!doctype html><html lang="ru"><meta charset="utf-8">'
        '<meta name="viewport" content="width=device-width,initial-scale=1">'
        '<meta http-equiv="Content-Security-Policy" content="default-src \'none\'; '
        "img-src 'self'; style-src 'unsafe-inline'\">"
        "<title>Динамика портфеля</title><style>body{font:16px system-ui,sans-serif;"
        "margin:24px auto;max-width:1100px;padding:0 14px;background:#f4f6fa;color:#101828}"
        "figure{margin:20px 0;background:white;border-radius:12px;overflow:hidden}"
        "img{display:block;width:100%;height:auto}p{line-height:1.6;color:#475467}"
        "@media(max-width:600px){figure{overflow-x:auto}img{min-width:720px}}"
        "</style><h1>Сохранённые снимки счёта</h1>"
        "<p>Рыночная история цен в этом представлении недоступна.</p>"
        f"<p>{escape(note)}</p><p>{escape(reference_label)}</p>"
        f"<p>{escape(LIMITATION)}</p>{''.join(cards)}</html>"
    )
    index_path = directory / "snapshots.html"
    private_write(index_path, html.encode("utf-8"))
    files["index"] = str(index_path.resolve())
    return files


def _market_assets(point):
    """Use actual exchange observations; never impute prices from account snapshots."""
    end = timestamp(point["observed_at"]).astimezone(MOSCOW).date()
    start = end - timedelta(days=30)
    assets = []
    raw_assets = (point["source"].get("asset_dynamics") or {}).get("assets") or []
    for asset in raw_assets:
        if not _managed(asset) or asset.get("instrument_type") not in ("STOCK", "BOND"):
            continue
        rows = {}
        for row in asset.get("history") or []:
            try:
                day = date.fromisoformat(str(row.get("trade_date")))
            except ValueError:
                continue
            price = number(row.get("close_price"))
            if start <= day <= end and price is not None and price > 0:
                rows[day] = {
                    "price": price,
                    "face": number(row.get("face_value")),
                    "value": number(row.get("fixed_quantity_clean_value_rub")),
                }
        if len(rows) >= 2:
            assets.append({**asset, "rows": dict(sorted(rows.items()))})
    return sorted(assets, key=lambda a: -(number(a.get("market_value_rub")) or Decimal(0)))


def _market_panel(
    observations, *, title, headline, subline, width=1040, height=380, unit="₽", color="#2563eb"
):
    """Straight segments link real trading observations; calendar weekends aren't missing data."""
    left, right, top, bottom = 91, width - 35, 139, height - 49
    first, last = observations[0][0], observations[-1][0]
    values = [value for _, value in observations if value is not None]
    out = [
        f'<rect width="{width}" height="{height}" rx="18" fill="#fff"/>',
        _text(25, 35, title, size=22, color="#17243a"),
        _text(25, 71, headline, size=25, color=color),
        _text(25, 99, subline, size=13, color="#69778a"),
    ]
    if not values:
        return "".join(out)
    low, high = min(values), max(values)
    pad = max((high - low) * Decimal("0.16"), abs(high) * Decimal("0.002"), Decimal("0.1"))
    low, high = low - pad, high + pad

    def x(day):
        return left + (right - left) * (day - first).days / max(1, (last - first).days)

    def y(value):
        return bottom - float((value - low) / (high - low)) * (bottom - top)

    for i in range(3):
        value = low + (high - low) * Decimal(i) / 2
        py = y(value)
        out.append(f'<line x1="{left}" x2="{right}" y1="{py:.1f}" y2="{py:.1f}" stroke="#edf0f5"/>')
        label = f"{value:,.1f}".replace(",", " ").replace(".", ",")
        out.append(_text(left - 11, round(py + 4, 1), label, size=12, extra='text-anchor="end"'))
    out.append(_text(left - 12, top - 15, unit, size=12, extra='text-anchor="end"'))
    for i in range(5):
        day = first + timedelta(days=round((last - first).days * i / 4))
        out.append(
            _text(
                round(x(day), 1),
                bottom + 28,
                day.strftime("%d.%m"),
                size=12,
                extra='text-anchor="middle"',
            )
        )
    segment = []
    segments = []
    for day, value in observations:
        if value is None:
            if segment:
                segments.append(segment)
            segment = []
            continue
        segment.append((day, value))
    if segment:
        segments.append(segment)
    for segment in segments:
        coords = " ".join(f"{x(day):.1f},{y(value):.1f}" for day, value in segment)
        out.append(
            f'<polyline data-source="MOEX" points="{coords}" fill="none" '
            f'stroke="{color}" stroke-width="3" stroke-linejoin="round"/>'
        )
        for day, value in segment:
            out.append(
                f'<circle cx="{x(day):.1f}" cy="{y(value):.1f}" r="2.5" fill="{color}">'
                f"<title>{day}: {value} {escape(unit)}</title></circle>"
            )
    return "".join(out)


def render_series(points, directory: Path, comparisons=None):
    """Market history is primary; sparse actual account snapshots are secondary."""
    files = _snapshot_series(points, directory, comparisons)
    current = max(points, key=lambda p: timestamp(p["observed_at"]))
    assets = _market_assets(current)
    files["snapshot_index"] = files["index"]
    if not assets:
        return files
    # A basket date requires actual valuations of every included constituent.
    # No forward fill, no reconstruction of past quantities or cash balances.
    supported = [a for a in assets if all(r["value"] is not None for r in a["rows"].values())]
    common = set.intersection(*(set(a["rows"]) for a in supported)) if supported else set()
    basket = [
        (day, sum((a["rows"][day]["value"] for a in supported), Decimal(0)))
        for day in sorted(common)
    ]
    main_cards = []
    if len(basket) >= 2 and basket[0][1] > 0:
        indexed = [(day, value / basket[0][1] * 100) for day, value in basket]
        title = "Рыночная история текущего набора бумаг"
        headline = f"{indexed[-1][1]:.2f}  ·  в начале 100".replace(".", ",")
        subline = (
            f"{len(supported)} позиций · на {basket[-1][0]:%d.%m}: {_format(basket[-1][1])}"
            " без НКД · количество зафиксировано сегодня"
        )
        path = directory / "market-dynamics.svg"
        private_write(
            path,
            _svg(
                _market_panel(
                    indexed, title=title, headline=headline, subline=subline, unit="Индекс"
                ),
                title,
                1040,
                380,
            ),
        )
        files["portfolio-dynamics"] = str(path.resolve())
        main_cards.append(
            '<figure><img src="market-dynamics.svg" alt="История текущего набора бумаг"></figure>'
        )
    largest, panels, asset_files = assets[:8], [], []
    for i, asset in enumerate(largest):
        rows = asset["rows"]
        first, last = next(iter(rows.values())), list(rows.values())[-1]
        faces = {row["face"] for row in rows.values() if row["face"] is not None}
        price_change = (last["price"] / first["price"] - 1) * 100 if len(faces) <= 1 else None
        change = (
            f"котировка {price_change:+.1f} %" if price_change is not None else "номинал менялся"
        )
        title = str(asset.get("name") or asset["ticker"])
        valuation = all(row["value"] is not None for row in rows.values())
        last_date = max(rows)
        last_value = last["value"] if valuation else last["price"]
        value_label = _format(last_value) if valuation else f"{last_value} % номинала"
        headline = f"{value_label}  ·  {change}".replace(".", ",")
        obs = [(day, row["value"] if valuation else row["price"]) for day, row in rows.items()]
        unit = (
            "₽" if valuation else ("% номинала" if asset.get("instrument_type") == "BOND" else "₽")
        )
        subline = str(asset["ticker"]) + (
            f" · на {last_date:%d.%m}, без НКД при текущем количестве"
            if valuation
            else f" · биржевая котировка на {last_date:%d.%m}"
        )
        color = "#2563eb" if price_change is None or price_change >= 0 else "#cf5966"
        panel = _market_panel(
            obs,
            title=title[:41],
            headline=headline,
            subline=subline,
            width=640,
            height=365,
            unit=unit,
            color=color,
        )
        panels.append(f'<g transform="translate({i % 2 * 650},{i // 2 * 380})">{panel}</g>')
        path = directory / f"market-asset-{i + 1:02d}.svg"
        private_write(path, _svg(panel, title, 640, 365))
        asset_files.append(str(path.resolve()))
    path = directory / "market-assets.svg"
    private_write(
        path,
        _svg(
            "".join(panels), "Рыночная история текущих активов", 1300, (len(largest) + 1) // 2 * 380
        ),
    )
    files["assets"], files["asset_charts"] = str(path.resolve()), asset_files
    main_cards.append(
        '<div class="assets">'
        + "".join(
            f'<figure><img src="{Path(p).name}" '
            f'alt="{escape(str(a.get("name") or a["ticker"]))}"></figure>'
            for p, a in zip(asset_files, largest, strict=True)
        )
        + "</div>"
    )
    html = (
        '<!doctype html><html lang="ru"><meta charset="utf-8">'
        '<meta name="viewport" content="width=device-width,initial-scale=1">'
        "<title>Рыночная история текущих активов</title><style>"
        "body{font:16px system-ui,sans-serif;margin:40px auto;max-width:1300px;padding:0 20px;"
        "background:#f5f7fb;color:#17243a}"
        "h1{font-size:32px;letter-spacing:-.7px;margin-bottom:12px}"
        "p{color:#69778a;line-height:1.6;max-width:920px}figure{margin:0 0 20px}"
        "img{width:100%;height:auto;display:block;border-radius:18px}"
        ".assets{display:grid;grid-template-columns:1fr 1fr;gap:16px}"
        "@media(max-width:850px){.assets{grid-template-columns:1fr}body{padding:0 10px}}"
        "</style><h1>Рыночная история текущих активов</h1>"
        "<p>Последний месяц по ежедневным данным Мосбиржи. "
        "Линии связывают реальные торговые наблюдения. "
        "Количество бумаг — сегодняшнее; кэш и заблокированные иностранные бумаги исключены.</p>"
        + "".join(main_cards)
        + "<p>Это ретроспективная оценка сегодняшнего набора бумаг, "
        "а не история стоимости счёта или его доходность. "
        "Купоны и амортизационные выплаты не добавлены.</p>"
        "<details><summary>Фактические снимки счёта и кредитный риск</summary>"
        '<p><a href="snapshots.html">Открыть сохранённые снимки счёта</a></p></details></html>'
    )
    path = directory / "index.html"
    private_write(path, html.encode())
    files["index"] = str(path.resolve())
    return files
