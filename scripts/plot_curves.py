"""Render an equity + drawdown SVG from a backtest equity-curve CSV.

No plotting dependency: the SVG is written directly, so the deliverable needs
nothing beyond the standard library. This is a presentation helper only; every
number it draws comes from the engine's CSV.

Usage:
    python scripts/plot_curves.py reports/scenario_development_equity.csv \
        reports/scenario_development_equity.svg "Development 2005-2014"
"""

from __future__ import annotations

import csv
import sys
from pathlib import Path

WIDTH = 1000
EQUITY_HEIGHT = 340
DRAWDOWN_HEIGHT = 140
MARGIN = 60
MAX_POINTS = 2000


def read_curve(path: Path) -> list[tuple[str, float, float]]:
    rows: list[tuple[str, float, float]] = []
    with path.open("r", encoding="utf-8", newline="") as handle:
        for record in csv.DictReader(handle):
            rows.append(
                (
                    record["time"],
                    float(record["equity"]),
                    float(record["drawdown"]),
                )
            )
    if len(rows) < 2:
        raise SystemExit(f"{path} has fewer than two equity points")
    return rows


def downsample(rows: list[tuple[str, float, float]]) -> list[tuple[str, float, float]]:
    if len(rows) <= MAX_POINTS:
        return rows
    stride = len(rows) / MAX_POINTS
    picked = [rows[int(index * stride)] for index in range(MAX_POINTS)]
    picked.append(rows[-1])
    return picked


def polyline(values: list[float], width: float, height: float, low: float, high: float) -> str:
    span = (high - low) or 1.0
    count = max(len(values) - 1, 1)
    return " ".join(
        f"{MARGIN + index / count * width:.2f},{height - (value - low) / span * (height - 20) - 10:.2f}"
        for index, value in enumerate(values)
    )


def area(values: list[float], width: float, height: float, low: float, high: float) -> str:
    span = (high - low) or 1.0
    count = max(len(values) - 1, 1)
    points = [
        f"{MARGIN + index / count * width:.2f},{height - (value - low) / span * (height - 20) - 10:.2f}"
        for index, value in enumerate(values)
    ]
    points.append(f"{MARGIN + width:.2f},{height - 10:.2f}")
    points.append(f"{MARGIN:.2f},{height - 10:.2f}")
    return " ".join(points)


def render(rows: list[tuple[str, float, float]], title: str) -> str:
    rows = downsample(rows)
    times = [row[0] for row in rows]
    equity = [row[1] for row in rows]
    drawdown = [row[2] for row in rows]

    plot_width = WIDTH - 2 * MARGIN
    low, high = min(equity), max(equity)
    if low == high:
        low, high = low - 1.0, high + 1.0
    dd_low, dd_high = 0.0, max(drawdown) or 1.0
    equity_top = 40
    dd_top = equity_top + EQUITY_HEIGHT + 50

    start_balance = equity[0]
    final = equity[-1]
    change = (final - start_balance) / start_balance * 100.0

    parts = [
        f'<svg xmlns="http://www.w3.org/2000/svg" width="{WIDTH}" '
        f'height="{dd_top + DRAWDOWN_HEIGHT + 50}" viewBox="0 0 {WIDTH} '
        f'{dd_top + DRAWDOWN_HEIGHT + 50}">',
        '<rect width="100%" height="100%" fill="#0f1115"/>',
        f'<text x="{MARGIN}" y="26" fill="#e6e8eb" font-family="monospace" '
        f'font-size="16">{title}</text>',
        f'<text x="{WIDTH - MARGIN}" y="26" fill="#9aa4b2" font-family="monospace" '
        f'font-size="13" text-anchor="end">equity {final:,.2f} '
        f'({change:+.2f} %)</text>',
        f'<text x="{MARGIN - 8}" y="{equity_top + 8}" fill="#9aa4b2" '
        f'font-family="monospace" font-size="11" text-anchor="end">{high:,.0f}</text>',
        f'<text x="{MARGIN - 8}" y="{equity_top + EQUITY_HEIGHT}" fill="#9aa4b2" '
        f'font-family="monospace" font-size="11" text-anchor="end">{low:,.0f}</text>',
        f'<rect x="{MARGIN}" y="{equity_top}" width="{plot_width}" '
        f'height="{EQUITY_HEIGHT}" fill="none" stroke="#252a33"/>',
        f'<polyline fill="none" stroke="#4fc3f7" stroke-width="1.4" points="'
        f'{polyline(equity, plot_width, equity_top + EQUITY_HEIGHT, low, high)}"/>',
        f'<text x="{MARGIN}" y="{dd_top - 12}" fill="#9aa4b2" '
        f'font-family="monospace" font-size="12">drawdown (peak to equity)</text>',
        f'<text x="{MARGIN - 8}" y="{dd_top + 8}" fill="#9aa4b2" '
        f'font-family="monospace" font-size="11" text-anchor="end">{dd_high:,.0f}</text>',
        f'<rect x="{MARGIN}" y="{dd_top}" width="{plot_width}" '
        f'height="{DRAWDOWN_HEIGHT}" fill="none" stroke="#252a33"/>',
        f'<polygon fill="#ef5350" fill-opacity="0.35" stroke="#ef5350" '
        f'stroke-width="1" points="'
        f'{area(drawdown, plot_width, dd_top + DRAWDOWN_HEIGHT, dd_low, dd_high)}"/>',
        f'<text x="{MARGIN}" y="{dd_top + DRAWDOWN_HEIGHT + 24}" fill="#6b7480" '
        f'font-family="monospace" font-size="11">{times[0]}</text>',
        f'<text x="{WIDTH - MARGIN}" y="{dd_top + DRAWDOWN_HEIGHT + 24}" '
        f'fill="#6b7480" font-family="monospace" font-size="11" '
        f'text-anchor="end">{times[-1]}</text>',
        f'<text x="{MARGIN}" y="{dd_top + DRAWDOWN_HEIGHT + 42}" fill="#6b7480" '
        f'font-family="monospace" font-size="10">source: {Path(sys.argv[1]).name}'
        f' ({len(rows)} plotted points)</text>',
        "</svg>",
    ]
    return "\n".join(parts) + "\n"


def main(argv: list[str]) -> int:
    if len(argv) < 3:
        print(__doc__)
        return 2
    source = Path(argv[1])
    target = Path(argv[2])
    title = argv[3] if len(argv) > 3 else source.stem
    rows = read_curve(source)
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(render(rows, title), encoding="utf-8")
    print(f"{target} written from {len(rows)} equity points")
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv))
