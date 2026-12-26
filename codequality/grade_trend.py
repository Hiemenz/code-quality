"""Grades over time: an append-only JSONL file and an HTML chart of it."""

import html
import json
from datetime import date


def record(results, path, today=None):
    """Append one line per graded repo."""
    day = (today or date.today()).isoformat()
    with open(path, "a", encoding="utf-8") as f:
        for r in results:
            if r.get("summary"):
                overall = r["summary"]["overall"]
                f.write(json.dumps({"date": day, "target": r["target"], "score": overall["score"]}) + "\n")


def load(path):
    """{target: [(date, score), ...]}, one point per day (the last wins)."""
    series = {}
    with open(path, encoding="utf-8") as f:
        for line in f:
            try:
                entry = json.loads(line)
                series.setdefault(entry["target"], {})[entry["date"]] = float(entry["score"])
            except (ValueError, KeyError, TypeError):
                continue  # a half-written line shouldn't lose the rest
    return {target: sorted(days.items()) for target, days in series.items()}


def _sparkline(points, width=240, height=40):
    step = width / max(len(points) - 1, 1)
    coords = " ".join(f"{i * step:.1f},{height - score / 100 * height:.1f}" for i, (_, score) in enumerate(points))
    return (f'<svg width="{width}" height="{height}" viewBox="-3 -3 {width + 6} {height + 6}">'
            f'<polyline fill="none" stroke="#2563eb" stroke-width="2" stroke-linecap="round" points="{coords}'
            f'{" " + coords if len(points) == 1 else ""}"/></svg>')


def render_chart(series):
    """Self-contained page: a 0-100 sparkline per repo, lowest latest score first."""
    rows = "".join(
        f"<tr><td>{html.escape(target)}<td>{_sparkline(points)}<td>{points[-1][1]:.1f}"
        f"<td>{points[-1][1] - points[0][1]:+.1f}<td>{html.escape(points[0][0])} to {html.escape(points[-1][0])}"
        for target, points in sorted(series.items(), key=lambda kv: (kv[1][-1][1], kv[0]))
    )
    return ("<!doctype html><meta charset=utf-8><title>Code quality over time</title>"
            "<style>body{font-family:sans-serif}td,th{padding:4px 12px;text-align:left}</style>"
            "<h1>Code quality over time</h1><table><tr><th>Repo<th>Trend (0-100)<th>Now<th>Change<th>Dates"
            f"{rows}</table>")
