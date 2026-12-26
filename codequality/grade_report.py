"""Output formats for `codequality grade` results."""

import csv
import html
import io
import json

from codequality.grade import is_stale, next_steps, printable


def weakest_category(summary):
    name, cat = min(summary["categories"].items(), key=lambda kv: (kv[1]["score"], kv[0]))
    return f"{name} {cat['score']:.0f}"


def render_table(results):
    """One line per target, plus the category breakdown for a single target."""
    lines = [f"{'Grade':<7}{'Score':>6}  {'Commit':<9}{'Weakest':<20}Repo"]
    for r in results:
        summary, sha = r.get("summary"), (r.get("commit") or "-")[:8]
        if summary:
            overall = summary["overall"]
            weakest = weakest_category(summary)
            lines.append(f"{overall['grade']:<7}{overall['score']:>6}  {sha:<9}{weakest:<20}{r['target']}")
        else:
            reason = r.get("error") or "no supported source files"
            lines.append(f"{'-':<7}{'-':>6}  {sha:<9}{'-':<20}{r['target']}  (not graded: {reason})")
    if len(results) == 1 and results[0].get("summary"):
        lines.append("")
        for name, cat in results[0]["summary"]["categories"].items():
            lines.append(f"  {name:<15}{cat['score']:>6}")
        lines.append("  coverage          n/a (not measured)")
        lines.append(f"\nSize: {_size(results[0]['summary'])}")
        if results[0]["summary"].get("note"):
            lines.append(f"Note: {results[0]['summary']['note']}")
        languages = results[0]["summary"].get("languages", {})
        if languages:
            lines.append("Languages: " + ", ".join(f"{k} {v}" for k, v in languages.items()))
    return "\n".join(lines)


def render_next_steps(results):
    """What each repo should change first, and roughly what it's worth."""
    lines = []
    for r in results:
        steps = next_steps(r["summary"]) if r.get("summary") else []
        if steps:
            lines.append(f"\nNext for {r['target']}:")
            lines += [f"  +{points:<5} {advice}" for points, advice in steps]
    return "\n".join(lines)


def render_stale(results):
    """Repos nobody has touched in two years, as archive candidates."""
    stale = [r for r in results if r.get("summary") and is_stale(r)]
    if not stale:
        return ""
    active = [r["summary"]["overall"]["score"] for r in results if r.get("summary") and not is_stale(r)]
    lines = [f"\nNo commits in 2+ years ({len(stale)}); consider archiving:"]
    lines += [f"  {r['last_commit']}  {r['target']}" for r in sorted(stale, key=lambda r: r["last_commit"])]
    if active:
        lines.append(f"Average of the {len(active)} active repos: {sum(active) / len(active):.1f}")
    return "\n".join(lines)


def _size(summary):
    totals = summary["summary"]
    return f"{totals['files_analyzed']} files, {totals['loc']} lines"


def _row(result):
    summary = result.get("summary")
    if not summary:
        return ["-", "-", (result.get("commit") or "-")[:8], result["target"]]
    overall = summary["overall"]
    return [overall["grade"], overall["score"], (result.get("commit") or "-")[:8], result["target"]]


def render_markdown(results):
    lines = ["| Grade | Score | Commit | Repo |", "|---|---|---|---|"]
    lines += ["| " + " | ".join(str(c).replace("|", "\\|") for c in _row(r)) + " |" for r in results]
    return "\n".join(lines)


def render_csv(results):
    out = io.StringIO()
    writer = csv.writer(out, lineterminator="\n")
    writer.writerow(["grade", "score", "commit", "repo"])
    writer.writerows(_row(r) for r in results)
    return out.getvalue().rstrip("\n")


def render_html(results):
    """Self-contained leaderboard page; every value is escaped."""
    rows = "".join(
        "<tr>" + "".join(f"<td>{html.escape(str(c))}</td>" for c in _row(r)) + "</tr>" for r in results
    )
    return (
        "<!doctype html><meta charset=utf-8><title>Code quality grades</title>"
        "<style>body{font-family:sans-serif}td,th{padding:4px 12px;text-align:left}</style>"
        "<h1>Code quality grades</h1><table><tr><th>Grade<th>Score<th>Commit<th>Repo</tr>"
        f"{rows}</table>"
    )


def render_top_findings(results, count):
    """The `count` most severe findings of each graded repo."""
    rank = {"error": 0, "warn": 1, "info": 2}
    lines = []
    for r in results:
        if not r.get("summary"):
            continue
        issues = sorted(r["summary"]["issues"], key=lambda i: (rank.get(i["severity"], 3), i["file"], i["line"]))
        lines.append(f"\n{r['target']}")
        lines += [printable(f"  [{i['severity']}] {i['file']}:{i['line']} {i['symbol']}") for i in issues[:count]]
    return "\n".join(lines)


def render_changes(results, previous):
    """One line per graded repo: old score, new score and the difference."""
    lines = ["Change since last run:"]
    for r in results:
        if not r.get("summary"):
            continue
        new = r["summary"]["overall"]["score"]
        old = (previous.get(r["target"]) or {}).get("summary")
        if old:
            was = old["overall"]["score"]
            before, after = old["overall"].get("grade", "?"), r["summary"]["overall"]["grade"]
            lines.append(f"  {new - was:+6.1f}  {before} {was} -> {after} {new}  {r['target']}")
        else:
            lines.append(f"     new  {new}  {r['target']}")
    return "\n".join(lines)


_SECRET_SYMBOLS = ("hardcoded-secret", "committed-secret-file", "secret-in-history")


def _secrets_by_file(result):
    """Secret finding counts per file; counts survive line numbers moving."""
    counts = {}
    for issue in ((result or {}).get("summary") or {}).get("issues", []):
        if issue["symbol"] in _SECRET_SYMBOLS:
            counts[issue["file"]] = counts.get(issue["file"], 0) + 1
    return counts


def render_digest(results, previous):
    """Short summary for a chat channel: what moved and any new secrets."""
    graded = [r for r in results if r.get("summary")]
    if not graded:
        return "Code quality digest: nothing to grade."
    average = sum(r["summary"]["overall"]["score"] for r in graded) / len(graded)
    lines = [f"Code quality digest: {len(graded)} repos, average {average:.1f}"]
    moves, leaks = [], []
    for r in graded:
        old = (previous or {}).get(r["target"])
        if old and old.get("summary"):
            change = r["summary"]["overall"]["score"] - old["summary"]["overall"]["score"]
            if abs(change) >= 0.5:
                moves.append((change, r["target"]))
        before = _secrets_by_file(old)
        # Without a baseline nothing is "new"; the first run just counts them.
        if previous:
            leaks += [f"{r['target']}: {path}" for path, n in _secrets_by_file(r).items() if n > before.get(path, 0)]
    if previous is None:
        flagged = sum(bool(_secrets_by_file(r)) for r in graded)
        lines.append(f"First run. {flagged} repos have possible secrets.")
    if leaks:
        lines += ["New possible secrets:"] + [f"  {leak}" for leak in leaks[:10]]
    for title, chosen in (("Better", sorted((m for m in moves if m[0] > 0), reverse=True)),
                          ("Worse", sorted(m for m in moves if m[0] < 0))):
        if chosen:
            lines += [f"{title}:"] + [f"  {change:+.1f} {target}" for change, target in chosen[:5]]
    lines += ["Lowest:"] + [f"  {r['summary']['overall']['score']} {r['target']}" for r in
                            sorted(graded, key=lambda r: r["summary"]["overall"]["score"])[:3]]
    return "\n".join(lines)


RENDERERS = {
    "html": render_html,
    "csv": render_csv,
    "text": render_table,
    "markdown": render_markdown,
    "json": lambda results: json.dumps(results, indent=2),
}
