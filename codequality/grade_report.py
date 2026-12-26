"""Output formats for `codequality grade` results."""

import csv
import io
import json


def render_table(results):
    """One line per target, plus the category breakdown for a single target."""
    lines = [f"{'Grade':<7}{'Score':>6}  {'Commit':<9}Repo"]
    for r in results:
        summary, sha = r.get("summary"), (r.get("commit") or "-")[:8]
        if summary:
            overall = summary["overall"]
            lines.append(f"{overall['grade']:<7}{overall['score']:>6}  {sha:<9}{r['target']}")
        else:
            reason = r.get("error") or "no supported source files"
            lines.append(f"{'-':<7}{'-':>6}  {sha:<9}{r['target']}  (not graded: {reason})")
    if len(results) == 1 and results[0].get("summary"):
        lines.append("")
        for name, cat in results[0]["summary"]["categories"].items():
            lines.append(f"  {name:<15}{cat['score']:>6}")
        lines.append("  coverage          n/a (not measured)")
    return "\n".join(lines)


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


RENDERERS = {
    "csv": render_csv,
    "text": render_table,
    "markdown": render_markdown,
    "json": lambda results: json.dumps(results, indent=2),
}
