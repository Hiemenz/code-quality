import argparse
import json
import os
import sys
from concurrent.futures import ProcessPoolExecutor
from concurrent.futures.process import BrokenProcessPool

from codequality import (
    __version__, ai_report, annotation_coverage, api_diff, arch_conformance, baseline as baseline_mod, churn,
    commit_lint, compliance,
    complexity_coverage_risk, complexity_regression_diff, complexity_trend, config_drift, config_validate, conventions,
    dead_code_confidence,
    dependency_check, dependency_risk, edit_distance, env_check, feature_flags, flakiness, grade, grade_report, grade_setup, grade_trend, hallucination_metrics,
    history_secrets, hotspots, large_files, migration_check, mutation, orphaned_config, ownership, pipeline,
    pr_comment, project_init, property_scaffold, report_compare, suppression_debt, todo_age,
)
from codequality.config import Config
from codequality.coverage_check import DEFAULT_TEST_COMMAND
from codequality.git_utils import GitError, get_changed_files, get_last_commit_subject, is_git_repo, resolve_default_base
from codequality.history import append_entry, read_entries, render_trend_text
from codequality.report import all_issues, build_summary, render_badge, render_gitlab, render_html, render_json, render_markdown, render_sarif, render_text
from codequality.scanner import discover_files, scan_changed, scan_repo
from codequality.scorer import compute_scores


def _add_common_args(p):
    p.add_argument("path", nargs="?", default=".", help="Repo/directory root to analyze (default: .)")
    p.add_argument("--config", help="Path to a .codequality.toml/.json config file")
    p.add_argument("--format", choices=["text", "json", "markdown", "sarif", "html", "badge", "gitlab"], default="text")
    p.add_argument("--output", "-o", help="Write report to a file instead of stdout")
    p.add_argument("--fail-under", type=float, default=None, help="Exit non-zero if the overall score is below this")
    p.add_argument("--no-color", action="store_true")
    p.add_argument(
        "--jobs", "-j", type=int, default=1, metavar="N",
        help="Analyze files with N parallel processes (0 = one per CPU; default 1). Output is identical for any value.",
    )
    p.add_argument("--exclude", action="append", default=[], help="Glob pattern to exclude (repeatable)")
    p.add_argument("--no-generic", action="store_true", help="Only analyze Python files (skip heuristic analyzers)")
    p.add_argument(
        "--include-generated", action="store_true",
        help="Score auto-detected generated files too (protobuf, migrations, ... -- see README; "
             "excluded by default)"
    )
    p.add_argument(
        "--baseline", metavar="FILE",
        help="Forgive issues already recorded in this baseline file (see `codequality baseline`)"
    )
    p.add_argument(
        "--check-imports", action="store_true",
        help="Flag Python imports that don't resolve in this environment (opt-in; see README)"
    )
    p.add_argument(
        "--check-types", action="store_true",
        help="Run mypy and fold its findings into the correctness category (opt-in; requires codequality[types])"
    )
    p.add_argument(
        "--check-coverage", action="store_true",
        help="Run the repo's own test suite under coverage.py (opt-in; requires codequality[coverage]; "
             "executes the repo's code -- see README)"
    )
    p.add_argument(
        "--test-command", default=None,
        help=f'Command to run under coverage, as args after "python -m" (default: "{DEFAULT_TEST_COMMAND}")'
    )
    p.add_argument(
        "--fail-on", metavar="CATEGORY",
        help="Exit non-zero if any issue in this category exists, regardless of the overall score "
             "(e.g. --fail-on security).  Repeatable (or comma-separated) to gate on multiple categories.",
        action="append", default=[],
    )
    p.add_argument(
        "--cross-project-dup", action="store_true",
        help="Also flag duplicate blocks against a persisted on-disk index shared across repos (opt-in: "
             "reads/writes a file outside this repo -- default ~/.cache/codequality/duplication_index.json)"
    )
    p.add_argument(
        "--dup-project-id", default=None,
        help="Identifier for this repo in the cross-project duplication index (default: its absolute path)"
    )
    p.add_argument(
        "--dup-index", default=None, metavar="FILE",
        help="Path to the cross-project duplication index file (default: ~/.cache/codequality/duplication_index.json)"
    )


def cmd_setup_grade(args):
    """Handle `codequality setup-grade`: write the badge and PR workflow."""
    try:
        changed = grade_setup.setup(os.path.abspath(args.path), force=args.force)
    except (ValueError, OSError) as e:
        print(f"error: {e}", file=sys.stderr)
        return 2
    print("Wrote " + ", ".join(changed) + ". Review, commit and push them to turn on the badge.")
    print("Note: the badge image only loads for public repos; PR comments work either way.")
    return 0


def _add_setup_grade_subparser(sub):
    p = sub.add_parser("setup-grade", help="Add a grade badge and PR grade comment to a repo")
    p.add_argument("path", nargs="?", default=".", help="Repo to set up (default: .)")
    p.add_argument("--force", action="store_true", help="Replace an existing workflow")


def _positive(text):
    value = int(text)
    if value < 1:
        raise argparse.ArgumentTypeError("must be 1 or more")
    return value


def _add_grade_subparser(sub):
    p = sub.add_parser(
        "grade", help="Grade repos by owner/repo, git URL or path, ignoring their own config",
    )
    p.add_argument("targets", nargs="*", metavar="REPO", help="owner/repo, git URL or local directory")
    p.add_argument("--owner", help="Also grade a GitHub user's or org's own repos (needs `gh`)")
    p.add_argument("--limit", type=_positive, default=30, help="Most repos to list with --owner (default: 30)")
    p.add_argument("--ref", help="Branch, tag or commit to grade (cloned repos only)")
    p.add_argument("--targets-file", metavar="FILE", help="Also grade the repos listed in FILE, one per line (# comments)")
    p.add_argument("--timeout", type=float, default=None, help="Seconds per git fetch (default: 300; 1800 with --history)")
    p.add_argument("--include-forks", action="store_true", help="With --owner, grade forks too")
    p.add_argument("--include-archived", action="store_true", help="With --owner, grade archived repos too")
    p.add_argument("--top", type=int, default=0, metavar="N", help="Also list the N worst findings per repo (text format)")
    p.add_argument("--sort", choices=["score", "name"], default="score", help="Order of results (default: worst score first)")
    p.add_argument("--exclude", action="append", default=[], help="Your own glob to skip in every repo (repeatable)")
    p.add_argument("--min-grade", choices=["A", "B", "C", "D"], help="Exit 1 if any graded repo is below this letter")
    p.add_argument("--require", action="append", default=[], metavar="CATEGORY=MIN", type=grade.parse_requirement,
                   help="Exit 1 if a category scores below MIN, e.g. security=80 (repeatable)")
    p.add_argument("--save", metavar="FILE", help="Also save full JSON results, for a later --compare")
    p.add_argument("--compare", metavar="FILE", help="Show the score change since a --save file")
    p.add_argument("--badges", metavar="DIR", help="Write a shields.io endpoint JSON file per graded repo")
    p.add_argument("--cache", metavar="DIR", help="Reuse a cloned repo result while its commit is unchanged")
    p.add_argument("--repo-jobs", type=_positive, default=1, metavar="N", help="Grade N repos at once (each then uses one process)")
    p.add_argument("--brief-files", type=_positive, default=15, metavar="N", help="Files listed in each brief (default: 15)")
    p.add_argument("--check-gaming", action="store_true", help="For local checkouts: exit 1 if uncommitted changes game the score")
    p.add_argument("--why", action="store_true", help="Show what to fix first (always shown for one repo)")
    p.add_argument("--digest", action="store_true", help="Short change summary for chat (use with --compare)")
    p.add_argument("--history", action="store_true", help="Also search git history for removed secrets (full clone)")
    p.add_argument("--vulns", action="store_true", help="Look up pinned dependencies in OSV (sends their names and versions)")
    p.add_argument("--ci-status", action="store_true", help="For GitHub repos: check the latest CI runs passed (needs gh)")
    p.add_argument("--trend-file", metavar="FILE", help="Append the scores to this history file")
    p.add_argument("--chart", metavar="FILE", help="Write an HTML chart of --trend-file")
    p.add_argument("--gaming-base", metavar="REF", help="With --check-gaming, also check commits since REF")
    p.add_argument("--brief", metavar="DIR", help="Write a fix brief per graded repo into DIR")
    p.add_argument("--format", choices=sorted(grade_report.RENDERERS), default="text")
    p.add_argument("--output", "-o", help="Write the result to a file instead of stdout")
    p.add_argument("--fail-under", type=float, default=None, help="Exit 1 if any graded repo scores below this")
    p.add_argument("--jobs", "-j", type=int, default=0, metavar="N", help="Parallel processes (default: one per CPU)")


def _add_scan_diff_subparsers(sub):
    scan_p = sub.add_parser("scan", help="Score the entire repository")
    _add_common_args(scan_p)
    scan_p.add_argument(
        "--record-history", metavar="FILE",
        help="Append this run's overall/category scores as a JSON line to FILE"
    )

    diff_p = sub.add_parser("diff", help="Score only the code changed relative to a git base")
    _add_common_args(diff_p)
    diff_p.add_argument("--base", default=None, help="Git ref to diff against (default: auto-detect)")
    diff_p.add_argument("--head", default=None, help="Git ref for the 'after' state (default: working tree)")
    diff_p.add_argument(
        "--task-description", default=None,
        help="Description of the intended change, for the scope-mismatch check (default: last commit subject)"
    )


def _add_trend_subparser(sub):
    trend_p = sub.add_parser("trend", help="Show the score trend recorded by `scan --record-history`")
    trend_p.add_argument("history_file", help="Path to the JSONL file written by --record-history")
    trend_p.add_argument("--format", choices=["text", "json"], default="text")
    trend_p.add_argument("--output", "-o", help="Write the report to a file instead of stdout")


def _add_baseline_subparser(sub):
    baseline_p = sub.add_parser(
        "baseline", help="Snapshot current issues so `--baseline FILE` only fails on new ones"
    )
    baseline_p.add_argument("path", nargs="?", default=".", help="Repo/directory root to snapshot (default: .)")
    baseline_p.add_argument("--config", help="Path to a .codequality.toml/.json config file")
    baseline_p.add_argument("--exclude", action="append", default=[], help="Glob pattern to exclude (repeatable)")
    baseline_p.add_argument("--no-generic", action="store_true", help="Only analyze Python files")
    baseline_p.add_argument(
        "--output", "-o", default=".codequality-baseline.json",
        help="Baseline file to write (default: .codequality-baseline.json)"
    )


def _add_churn_subparser(sub):
    churn_p = sub.add_parser(
        "churn", help="Compare how often AI-assisted vs. human commits need rework soon after landing"
    )
    churn_p.add_argument("path", nargs="?", default=".", help="Git repo root (default: .)")
    churn_p.add_argument(
        "--marker", default=churn.DEFAULT_MARKER,
        help=f'Substring in the commit message that marks it AI-assisted (default: "{churn.DEFAULT_MARKER}")'
    )
    churn_p.add_argument(
        "--window-days", type=int, default=churn.DEFAULT_WINDOW_DAYS,
        help=f"Days after a commit to look for follow-up changes to the same files "
             f"(default: {churn.DEFAULT_WINDOW_DAYS})"
    )
    churn_p.add_argument("--since", default=None, help="Only consider commits since this date/ref (git --since syntax)")
    churn_p.add_argument("--format", choices=["text", "json"], default="text")
    churn_p.add_argument("--output", "-o", help="Write the report to a file instead of stdout")


def _add_edit_distance_subparser(sub):
    edit_distance_p = sub.add_parser(
        "edit-distance", help="Compare how much of AI-assisted vs. human commits' added lines survive to HEAD"
    )
    edit_distance_p.add_argument("path", nargs="?", default=".", help="Git repo root (default: .)")
    edit_distance_p.add_argument(
        "--marker", default=edit_distance.DEFAULT_MARKER,
        help=f'Substring in the commit message that marks it AI-assisted (default: "{edit_distance.DEFAULT_MARKER}")'
    )
    edit_distance_p.add_argument(
        "--since", default=None, help="Only consider commits since this date/ref (git --since syntax)"
    )
    edit_distance_p.add_argument("--format", choices=["text", "json"], default="text")
    edit_distance_p.add_argument("--output", "-o", help="Write the report to a file instead of stdout")


def _add_commit_lint_subparser(sub):
    commit_lint_p = sub.add_parser(
        "commit-lint", help="Check commit subject lines against fixed, deterministic quality rules"
    )
    commit_lint_p.add_argument("path", nargs="?", default=".", help="Git repo root (default: .)")
    commit_lint_p.add_argument(
        "--marker", default=commit_lint.DEFAULT_MARKER,
        help=f'Substring in the commit message that marks it AI-assisted (default: "{commit_lint.DEFAULT_MARKER}")'
    )
    commit_lint_p.add_argument(
        "--since", default=None, help="Only consider commits since this date/ref (git --since syntax)"
    )
    commit_lint_p.add_argument(
        "--strict", action="store_true",
        help="Also apply the trailing-period and not-capitalized rules (off by default -- more "
             "contentious style opinions)"
    )
    commit_lint_p.add_argument("--format", choices=["text", "json"], default="text")
    commit_lint_p.add_argument("--output", "-o", help="Write the report to a file instead of stdout")


def _add_scaffold_subparser(sub):
    scaffold_p = sub.add_parser(
        "scaffold-properties",
        help="Report property-based test usage and generate Hypothesis test stubs (Python only)"
    )
    scaffold_p.add_argument("path", nargs="?", default=".", help="Repo/directory root to scan (default: .)")
    scaffold_p.add_argument("--config", help="Path to a .codequality.toml/.json config file")
    scaffold_p.add_argument("--exclude", action="append", default=[], help="Glob pattern to exclude (repeatable)")
    scaffold_p.add_argument("--max", type=int, default=25, help="Maximum number of stub tests to generate")
    scaffold_p.add_argument(
        "--output", "-o", default="property_test_stubs.py",
        help="Stub file to write (default: property_test_stubs.py)"
    )


def _add_mutation_subparser(sub):
    mutation_p = sub.add_parser(
        "mutation",
        help="Run mutation testing (mutmut) -- slow; requires [tool.mutmut] config and codequality[mutation]"
    )
    mutation_p.add_argument("path", nargs="?", default=".", help="Repo root with a [tool.mutmut] config (default: .)")
    mutation_p.add_argument("--format", choices=["text", "json"], default="text")
    mutation_p.add_argument("--output", "-o", help="Write the report to a file instead of stdout")


def _add_flakiness_subparser(sub):
    flakiness_p = sub.add_parser(
        "flakiness",
        help="Rerun the repo's own test suite multiple times and report tests whose pass/fail result "
             "isn't stable across runs -- executes the repo's code repeatedly and can be slow"
    )
    flakiness_p.add_argument("path", nargs="?", default=".", help="Repo root to test (default: .)")
    flakiness_p.add_argument(
        "--runs", type=int, default=flakiness.DEFAULT_RUNS,
        help=f"Number of times to run the test suite (default: {flakiness.DEFAULT_RUNS})"
    )
    flakiness_p.add_argument(
        "--test-command", default=None,
        help=f'Command to run, as args after "python -m" (default: "{flakiness.DEFAULT_TEST_COMMAND}")'
    )
    flakiness_p.add_argument("--format", choices=["text", "json"], default="text")
    flakiness_p.add_argument("--output", "-o", help="Write the report to a file instead of stdout")


def _add_pipeline_subparser(sub):
    pipeline_p = sub.add_parser(
        "pipeline",
        help="Run the repo's own format/lint/test/... commands (from [pipeline] config), plus codequality's "
             "own scan, as one combined gate"
    )
    pipeline_p.add_argument("path", nargs="?", default=".", help="Repo root to run the pipeline in (default: .)")
    pipeline_p.add_argument("--config", help="Path to a .codequality.toml/.json config file")
    pipeline_p.add_argument(
        "--fail-under", type=float, default=None,
        help="Exit non-zero if codequality's own score is below this, even if every external step passed"
    )
    pipeline_p.add_argument("--format", choices=["text", "json"], default="text")
    pipeline_p.add_argument("--output", "-o", help="Write the report to a file instead of stdout")
    pipeline_p.add_argument("--exclude", action="append", default=[], help="Glob pattern to exclude (repeatable)")
    pipeline_p.add_argument("--no-generic", action="store_true", help="Only analyze Python files")
    pipeline_p.add_argument(
        "--continue-on-failure", action="store_true",
        help="Run every configured step even after one fails, instead of stopping at the first failure"
    )


def _add_complexity_trend_subparser(sub):
    ct_p = sub.add_parser(
        "complexity-trend",
        help="Track per-function cyclomatic complexity across repeated runs (own snapshot file, "
             "separate from `scan --record-history`/`trend`)"
    )
    ct_sub = ct_p.add_subparsers(dest="ct_mode", required=True)

    snap_p = ct_sub.add_parser(
        "snapshot", help="Append a snapshot of every function's current complexity to a JSONL file"
    )
    snap_p.add_argument("path", nargs="?", default=".", help="Repo/directory root to scan (default: .)")
    snap_p.add_argument("--config", help="Path to a .codequality.toml/.json config file")
    snap_p.add_argument("--exclude", action="append", default=[], help="Glob pattern to exclude (repeatable)")
    snap_p.add_argument("--no-generic", action="store_true", help="Only analyze Python files")
    snap_p.add_argument(
        "--output", "-o", required=True, metavar="FILE",
        help="Snapshot JSONL file to append this run's snapshot to (created if missing)"
    )

    show_p = ct_sub.add_parser(
        "show",
        help="Report which functions have gotten more complex between the earliest and most recent snapshot"
    )
    show_p.add_argument("snapshot_file", help="Path to the JSONL file written by `complexity-trend snapshot`")
    show_p.add_argument("--top", type=int, default=25, help="Max number of functions to report (default: 25)")
    show_p.add_argument("--format", choices=["text", "json"], default="text")
    show_p.add_argument("--output", "-o", help="Write the report to a file instead of stdout")


def _add_api_diff_subparser(sub):
    api_diff_p = sub.add_parser(
        "api-diff",
        help="Compare every Python file's public API between two arbitrary git refs (e.g. two tags)"
    )
    api_diff_p.add_argument("path", nargs="?", default=".", help="Git repo root to compare (default: .)")
    api_diff_p.add_argument(
        "--from", dest="from_ref", required=True, metavar="REF", help="Git ref for the 'before' state"
    )
    api_diff_p.add_argument(
        "--to", dest="to_ref", default="HEAD", metavar="REF", help="Git ref for the 'after' state (default: HEAD)"
    )
    api_diff_p.add_argument("--format", choices=["text", "json"], default="text")
    api_diff_p.add_argument("--output", "-o", help="Write the report to a file instead of stdout")


def _add_complexity_regression_subparser(sub):
    cr_p = sub.add_parser(
        "complexity-regression",
        help="Compare every Python function's cyclomatic complexity between two arbitrary git refs "
             "(e.g. two tags), flagging functions that got significantly more complex"
    )
    cr_p.add_argument("path", nargs="?", default=".", help="Git repo root to compare (default: .)")
    cr_p.add_argument(
        "--from", dest="from_ref", required=True, metavar="REF", help="Git ref for the 'before' state"
    )
    cr_p.add_argument(
        "--to", dest="to_ref", default="HEAD", metavar="REF", help="Git ref for the 'after' state (default: HEAD)"
    )
    cr_p.add_argument(
        "--threshold", type=int, default=complexity_regression_diff.DEFAULT_THRESHOLD,
        help="Absolute complexity increase above which a function is flagged "
             f"(default: {complexity_regression_diff.DEFAULT_THRESHOLD})"
    )
    cr_p.add_argument("--format", choices=["text", "json"], default="text")
    cr_p.add_argument("--output", "-o", help="Write the report to a file instead of stdout")


def _add_hallucination_rate_subparser(sub):
    hall_p = sub.add_parser(
        "hallucination-rate",
        help="Roll up --check-imports/--check-types findings by AI-assisted vs. human git-blame attribution"
    )
    hall_p.add_argument("path", nargs="?", default=".", help="Repo/directory root to analyze (default: .)")
    hall_p.add_argument("--config", help="Path to a .codequality.toml/.json config file")
    hall_p.add_argument("--exclude", action="append", default=[], help="Glob pattern to exclude (repeatable)")
    hall_p.add_argument(
        "--check-imports", action="store_true",
        help="Roll up unresolved-import findings (at least one of --check-imports/--check-types is required)"
    )
    hall_p.add_argument(
        "--check-types", action="store_true",
        help="Roll up mypy type-error findings (requires codequality[types])"
    )
    hall_p.add_argument(
        "--marker", default=hallucination_metrics.DEFAULT_MARKER,
        help=f'Substring marking a commit AI-assisted (default: "{hallucination_metrics.DEFAULT_MARKER}")'
    )
    hall_p.add_argument("--format", choices=["text", "json"], default="text")
    hall_p.add_argument("--output", "-o", help="Write the report to a file instead of stdout")


def _add_ownership_subparser(sub):
    ownership_p = sub.add_parser(
        "ownership",
        help="Per-file author concentration (bus factor) plus the fraction of each file's lines "
             "that trace to an AI-assisted commit"
    )
    ownership_p.add_argument("path", nargs="?", default=".", help="Repo/directory root to analyze (default: .)")
    ownership_p.add_argument(
        "--marker", default=ownership.DEFAULT_MARKER,
        help=f'Substring in the commit message that marks it AI-assisted (default: "{ownership.DEFAULT_MARKER}")'
    )
    ownership_p.add_argument(
        "--threshold", type=float, default=ownership.DEFAULT_THRESHOLD,
        help=f"Single-identity line share at/above which a file is flagged low-bus-factor "
             f"(default: {ownership.DEFAULT_THRESHOLD})"
    )
    ownership_p.add_argument("--format", choices=["text", "json"], default="text")
    ownership_p.add_argument("--output", "-o", help="Write the report to a file instead of stdout")


def _add_todo_age_subparser(sub):
    todo_age_p = sub.add_parser(
        "todo-age",
        help="Age every TODO/FIXME/XXX/HACK marker via git blame, grouped by AI-assisted vs. human commit"
    )
    todo_age_p.add_argument("path", nargs="?", default=".", help="Repo/directory root to scan (default: .)")
    todo_age_p.add_argument(
        "--marker", default=todo_age.DEFAULT_MARKER,
        help=f'Substring in the commit message that marks it AI-assisted (default: "{todo_age.DEFAULT_MARKER}")'
    )
    todo_age_p.add_argument(
        "--stale-days", type=int, default=todo_age.DEFAULT_STALE_DAYS,
        help=f"Age in days after which a TODO/FIXME is flagged stale (default: {todo_age.DEFAULT_STALE_DAYS})"
    )
    todo_age_p.add_argument("--format", choices=["text", "json"], default="text")
    todo_age_p.add_argument("--output", "-o", help="Write the report to a file instead of stdout")


def _add_dead_code_confidence_subparser(sub):
    dcc_p = sub.add_parser(
        "dead-code-confidence",
        help="Age every cross-file dead-code finding via git blame -- how long has it looked unused, "
             "and how safe is it to remove"
    )
    dcc_p.add_argument("path", nargs="?", default=".", help="Repo/directory root to analyze (default: .)")
    dcc_p.add_argument("--config", help="Path to a .codequality.toml/.json config file")
    dcc_p.add_argument("--exclude", action="append", default=[], help="Glob pattern to exclude (repeatable)")
    dcc_p.add_argument(
        "--stale-days", type=int, default=dead_code_confidence.DEFAULT_STALE_DAYS,
        help=f"Age in days at/above which a finding is 'high' confidence, half of which is 'medium' "
             f"(default: {dead_code_confidence.DEFAULT_STALE_DAYS})"
    )
    dcc_p.add_argument("--format", choices=["text", "json"], default="text")
    dcc_p.add_argument("--output", "-o", help="Write the report to a file instead of stdout")


def _add_ai_report_subparser(sub):
    ai_report_p = sub.add_parser(
        "ai-report",
        help="One dashboard rolling up churn/edit-distance/commit-lint/hallucination-rate: AI-assisted vs. human"
    )
    ai_report_p.add_argument("path", nargs="?", default=".", help="Git repo root (default: .)")
    ai_report_p.add_argument("--config", help="Path to a .codequality.toml/.json config file")
    ai_report_p.add_argument("--exclude", action="append", default=[], help="Glob pattern to exclude (repeatable)")
    ai_report_p.add_argument(
        "--marker", default=ai_report.DEFAULT_MARKER,
        help=f'Substring in the commit message that marks it AI-assisted (default: "{ai_report.DEFAULT_MARKER}")'
    )
    ai_report_p.add_argument(
        "--since", default=None, help="Only consider commits since this date/ref (git --since syntax)"
    )
    ai_report_p.add_argument(
        "--check-imports", action="store_true",
        help="Also roll up the hallucination-rate row via unresolved-import findings (opt-in; see README)"
    )
    ai_report_p.add_argument(
        "--check-types", action="store_true",
        help="Also roll up the hallucination-rate row via mypy findings (opt-in; requires codequality[types])"
    )
    ai_report_p.add_argument("--format", choices=["text", "json"], default="text")
    ai_report_p.add_argument("--output", "-o", help="Write the report to a file instead of stdout")


def _add_dependency_check_subparser(sub):
    dep_p = sub.add_parser(
        "dependency-check",
        help="Structural consistency checks on requirements.txt/pyproject.toml/package.json (pinning "
             "consistency, cross-file duplicates, unpinned deps in a lockfile repo) -- offline, no registry calls"
    )
    dep_p.add_argument("path", nargs="?", default=".", help="Repo root to check (default: .)")
    dep_p.add_argument("--format", choices=["text", "json"], default="text")
    dep_p.add_argument("--output", "-o", help="Write the report to a file instead of stdout")


def _add_dependency_risk_subparser(sub):
    dep_risk_p = sub.add_parser(
        "dependency-risk",
        help="Rank declared dependencies by Python-import usage count x dependency-check's own structural "
             "risk flags -- offline, no registry calls, NOT a staleness/CVE check (see README)"
    )
    dep_risk_p.add_argument("path", nargs="?", default=".", help="Repo root to analyze (default: .)")
    dep_risk_p.add_argument("--config", help="Path to a .codequality.toml/.json config file")
    dep_risk_p.add_argument("--exclude", action="append", default=[], help="Glob pattern to exclude (repeatable)")
    dep_risk_p.add_argument("--top", type=int, default=25, help="Max number of packages to report (default: 25)")
    dep_risk_p.add_argument("--format", choices=["text", "json"], default="text")
    dep_risk_p.add_argument("--output", "-o", help="Write the report to a file instead of stdout")


def _add_compliance_subparser(sub):
    compliance_p = sub.add_parser(
        "compliance",
        help="Group security findings by CWE/OWASP Top 10 2021 for an audit-style report -- pure "
             "re-grouping of existing scan/diff findings, no new network-facing detection"
    )
    compliance_p.add_argument("path", nargs="?", default=".", help="Repo root to check (default: .)")
    compliance_p.add_argument("--config", help="Path to a .codequality.toml/.json config file")
    compliance_p.add_argument("--exclude", action="append", default=[], help="Glob pattern to exclude (repeatable)")
    compliance_p.add_argument(
        "--base", default=None,
        help="Scope to a git diff against this ref instead of the whole repo (same semantics as `codequality diff`)"
    )
    compliance_p.add_argument("--format", choices=["text", "json"], default="text")
    compliance_p.add_argument("--output", "-o", help="Write the report to a file instead of stdout")


def _add_pr_comment_subparser(sub):
    prc_p = sub.add_parser(
        "pr-comment",
        help="Post scan findings on changed lines as inline GitHub PR review comments -- opt-in network "
             "access via the 'gh' CLI (see README); defaults to a dry-run preview, pass --post to send"
    )
    prc_p.add_argument("pr", type=int, help="Pull request number")
    prc_p.add_argument("path", nargs="?", default=".", help="Repo root to scan (default: .)")
    prc_p.add_argument("--repo", default=None, help="owner/repo (default: auto-detected via `gh repo view`)")
    prc_p.add_argument("--config", help="Path to a .codequality.toml/.json config file")
    prc_p.add_argument("--exclude", action="append", default=[], help="Glob pattern to exclude (repeatable)")
    prc_p.add_argument(
        "--max-comments", type=int, default=50,
        help="Cap on inline comments in one review; excess in-diff findings are summarized instead (default: 50)"
    )
    prc_p.add_argument(
        "--post", action="store_true",
        help="Actually call the GitHub API and post the review. Without this flag, prints a dry-run "
             "preview of exactly what would be posted and exits without any network access."
    )


def _add_orphaned_config_subparser(sub):
    oc_p = sub.add_parser(
        "orphaned-config",
        help="Flag CI workflows/docker-compose files/Makefiles that reference a local script or path "
             "that no longer exists -- structural, no judgment about whether the feature is still wanted"
    )
    oc_p.add_argument("path", nargs="?", default=".", help="Repo root to check (default: .)")
    oc_p.add_argument("--format", choices=["text", "json"], default="text")
    oc_p.add_argument("--output", "-o", help="Write the report to a file instead of stdout")


def _add_hotspots_subparser(sub):
    hotspots_p = sub.add_parser(
        "hotspots",
        help="Rank files by complexity x change frequency (Michael Feathers' \"hotspot\" technique) -- "
             "the files most worth a closer look first"
    )
    hotspots_p.add_argument("path", nargs="?", default=".", help="Repo/directory root to analyze (default: .)")
    hotspots_p.add_argument("--config", help="Path to a .codequality.toml/.json config file")
    hotspots_p.add_argument("--exclude", action="append", default=[], help="Glob pattern to exclude (repeatable)")
    hotspots_p.add_argument("--no-generic", action="store_true", help="Only analyze Python files")
    hotspots_p.add_argument(
        "--since", default=None, help="Only consider commits since this date/ref (git --since syntax)"
    )
    hotspots_p.add_argument("--top", type=int, default=25, help="Max number of files to report (default: 25)")
    hotspots_p.add_argument("--format", choices=["text", "json"], default="text")
    hotspots_p.add_argument("--output", "-o", help="Write the report to a file instead of stdout")


def _add_complexity_coverage_risk_subparser(sub):
    ccr_p = sub.add_parser(
        "complexity-coverage-risk",
        help="Rank files by complexity x whether a matching test file exists at all -- what to test first"
    )
    ccr_p.add_argument("path", nargs="?", default=".", help="Repo/directory root to analyze (default: .)")
    ccr_p.add_argument("--config", help="Path to a .codequality.toml/.json config file")
    ccr_p.add_argument("--exclude", action="append", default=[], help="Glob pattern to exclude (repeatable)")
    ccr_p.add_argument("--no-generic", action="store_true", help="Only analyze Python files")
    ccr_p.add_argument("--top", type=int, default=25, help="Max number of files to report (default: 25)")
    ccr_p.add_argument("--format", choices=["text", "json"], default="text")
    ccr_p.add_argument("--output", "-o", help="Write the report to a file instead of stdout")


def _add_conventions_subparser(sub):
    conv_p = sub.add_parser(
        "conventions",
        help="Learn the repo's own dominant conventions (type hints, quotes, docstring style, string "
             "formatting) and report files that deviate -- the repo itself is the baseline; report-only"
    )
    conv_p.add_argument("path", nargs="?", default=".", help="Repo/directory root to analyze (default: .)")
    conv_p.add_argument("--config", help="Path to a .codequality.toml/.json config file")
    conv_p.add_argument("--exclude", action="append", default=[], help="Glob pattern to exclude (repeatable)")
    conv_p.add_argument("--format", choices=["text", "json"], default="text")
    conv_p.add_argument("--output", "-o", help="Write the report to a file instead of stdout")


def _add_env_check_subparser(sub):
    env_p = sub.add_parser(
        "env-check",
        help="Compare env vars actually referenced in code against what's documented in .env.example/README.md"
    )
    env_p.add_argument("path", nargs="?", default=".", help="Repo/directory root to check (default: .)")
    env_p.add_argument("--config", help="Path to a .codequality.toml/.json config file")
    env_p.add_argument("--exclude", action="append", default=[], help="Glob pattern to exclude (repeatable)")
    env_p.add_argument("--format", choices=["text", "json"], default="text")
    env_p.add_argument("--output", "-o", help="Write the report to a file instead of stdout")


def _add_history_secrets_subparser(sub):
    hs_p = sub.add_parser(
        "history-secrets",
        help="Find hardcoded-secret-looking lines ever committed, even if later removed from HEAD "
             "(a plain scan/diff only ever looks at the current working tree)"
    )
    hs_p.add_argument("path", nargs="?", default=".", help="Git repo root to scan (default: .)")
    hs_p.add_argument(
        "--since", default=None, metavar="REF",
        help="Only walk commits reachable from HEAD but not from this ref (git 'REF..HEAD' range). "
             "Unlike other subcommands' date-based --since, this is a git ref/tag/sha."
    )
    hs_p.add_argument(
        "--max-commits", type=int, default=history_secrets.DEFAULT_MAX_COMMITS,
        help=f"Cap on how many of the most recent commits to walk (default: {history_secrets.DEFAULT_MAX_COMMITS}) "
             "-- diffing every commit in a large repo's full history can be slow"
    )
    hs_p.add_argument(
        "--all-commits", action="store_true",
        help="Scan the entire history instead of capping at --max-commits"
    )
    hs_p.add_argument("--format", choices=["text", "json"], default="text")
    hs_p.add_argument("--output", "-o", help="Write the report to a file instead of stdout")


def _add_large_files_subparser(sub):
    lf_p = sub.add_parser(
        "large-files",
        help="Flag oversized or binary files tracked in git (accidental node_modules/build-artifact/"
             "dataset commits) -- reads git ls-tree, no code parsing"
    )
    lf_p.add_argument("path", nargs="?", default=".", help="Git repo root to check (default: .)")
    lf_p.add_argument("--config", help="Path to a .codequality.toml/.json config file (only .exclude is used)")
    lf_p.add_argument("--exclude", action="append", default=[], help="Glob pattern to exclude (repeatable)")
    lf_p.add_argument(
        "--max-size-mb", type=float, default=large_files.DEFAULT_MAX_SIZE_MB,
        help=f"Flag tracked files larger than this many MB as large-file (default: {large_files.DEFAULT_MAX_SIZE_MB})"
    )
    lf_p.add_argument("--format", choices=["text", "json"], default="text")
    lf_p.add_argument("--output", "-o", help="Write the report to a file instead of stdout")


def _add_config_drift_subparser(sub):
    cd_p = sub.add_parser(
        "config-drift",
        help="Compare key sets across sibling per-environment config files (.env variants, or a "
             "config/environments/envs directory) and flag keys missing in one but present in a sibling"
    )
    cd_p.add_argument("path", nargs="?", default=".", help="Repo root to check (default: .)")
    cd_p.add_argument("--format", choices=["text", "json"], default="text")
    cd_p.add_argument("--output", "-o", help="Write the report to a file instead of stdout")


def _add_migration_check_subparser(sub):
    mc_p = sub.add_parser(
        "migration-check",
        help="Flag Django/Alembic/raw-SQL migrations that can't be rolled back (missing reverse_code, "
             "an empty downgrade(), or a *.up.sql with no matching *.down.sql) -- structural only, "
             "never connects to a database"
    )
    mc_p.add_argument("path", nargs="?", default=".", help="Repo root to check (default: .)")
    mc_p.add_argument("--format", choices=["text", "json"], default="text")
    mc_p.add_argument("--output", "-o", help="Write the report to a file instead of stdout")


def _add_feature_flags_subparser(sub):
    ff_p = sub.add_parser(
        "feature-flags",
        help="Age every feature-flag-looking reference/definition via git blame -- flags whose oldest "
             "reference is past --stale-days are candidates for cleanup (best-effort idiom matching, see README)"
    )
    ff_p.add_argument("path", nargs="?", default=".", help="Repo/directory root to scan (default: .)")
    ff_p.add_argument("--exclude", action="append", default=[], help="Glob pattern to exclude (repeatable)")
    ff_p.add_argument(
        "--stale-days", type=int, default=feature_flags.DEFAULT_STALE_DAYS,
        help=f"Age in days after which a flag's oldest reference is flagged stale "
             f"(default: {feature_flags.DEFAULT_STALE_DAYS})"
    )
    ff_p.add_argument("--format", choices=["text", "json"], default="text")
    ff_p.add_argument("--output", "-o", help="Write the report to a file instead of stdout")


def _add_arch_conformance_subparser(sub):
    ac_p = sub.add_parser(
        "arch-conformance",
        help="Config-driven import-direction check: flags a declared layer importing from an earlier "
             "layer (see [architecture].layers in README) -- entirely opt-in, no-op without config"
    )
    ac_p.add_argument("path", nargs="?", default=".", help="Repo/directory root to check (default: .)")
    ac_p.add_argument("--config", help="Path to a .codequality.toml/.json config file")
    ac_p.add_argument("--exclude", action="append", default=[], help="Glob pattern to exclude (repeatable)")
    ac_p.add_argument("--format", choices=["text", "json"], default="text")
    ac_p.add_argument("--output", "-o", help="Write the report to a file instead of stdout")


def _add_config_check_subparser(sub):
    cc_p = sub.add_parser(
        "config-check",
        help="Validate a codequality config file (.codequality.toml/.json or pyproject.toml [tool.codequality]) "
             "for unknown keys, wrong value types, and contradictory settings -- purely structural, "
             "no scanning"
    )
    cc_p.add_argument("path", nargs="?", default=".", help="Repo root to find the config in (default: .)")
    cc_p.add_argument("--config", help="Explicit path to a config file")
    cc_p.add_argument("--format", choices=["text", "json"], default="text")
    cc_p.add_argument("--output", "-o", help="Write the report to a file instead of stdout")


def _add_annotation_coverage_subparser(sub):
    ac_p = sub.add_parser(
        "annotation-coverage",
        help="Report what fraction of public function signatures have type annotations "
             "(Python only; purely structural AST analysis, no type-checker invoked)"
    )
    ac_p.add_argument("path", nargs="?", default=".", help="Repo/directory root to scan (default: .)")
    ac_p.add_argument("--exclude", action="append", default=[], help="Glob pattern to exclude (repeatable)")
    ac_p.add_argument(
        "--min-coverage", type=float, default=0.0, metavar="PCT",
        help="Highlight functions/files below this percentage (0–100, default: 0 -- informational only)"
    )
    ac_p.add_argument(
        "--include-dunders", action="store_true",
        help="Include dunder methods (__init__, __str__, ...) in the coverage count"
    )
    ac_p.add_argument("--format", choices=["text", "json"], default="text")
    ac_p.add_argument("--output", "-o", help="Write the report to a file instead of stdout")


def _add_compare_subparser(sub):
    cmp_p = sub.add_parser(
        "compare",
        help="Compare two scan --format json reports and show the score delta; "
             "exit non-zero on regression beyond --tolerance"
    )
    cmp_p.add_argument("before", metavar="BEFORE.json", help="Path to the earlier scan JSON report")
    cmp_p.add_argument("after", metavar="AFTER.json", help="Path to the later scan JSON report")
    cmp_p.add_argument(
        "--tolerance", type=float, default=0.0,
        help="Acceptable score drop in points before counting as a regression (default: 0 -- any drop fails)"
    )
    cmp_p.add_argument("--format", choices=["text", "json"], default="text")
    cmp_p.add_argument("--output", "-o", help="Write the report to a file instead of stdout")


def _add_init_subparser(sub):
    init_p = sub.add_parser(
        "init",
        help="Scaffold a .codequality.toml config and a GitHub Actions CI workflow "
             "into the target repository"
    )
    init_p.add_argument("path", nargs="?", default=".", help="Repo root to initialise (default: .)")
    init_p.add_argument(
        "--fail-under", type=float, default=70.0,
        help="fail_under threshold to write into the config and CI workflow (default: 70)"
    )
    init_p.add_argument("--force", action="store_true", help="Overwrite existing files")
    init_p.add_argument(
        "--config-only", action="store_true", help="Only create .codequality.toml, skip the CI workflow"
    )
    init_p.add_argument(
        "--ci-only", action="store_true", help="Only create the CI workflow, skip .codequality.toml"
    )


def _add_suppression_debt_subparser(sub):
    sd_p = sub.add_parser(
        "suppression-debt",
        help="Age blanket (unscoped) inline suppressions (# noqa, # type: ignore, "
             "codequality: ignore) via git blame -- shows how long each has been "
             "silencing the checker without a specific rule listed"
    )
    sd_p.add_argument("path", nargs="?", default=".", help="Repo/directory root to scan (default: .)")
    sd_p.add_argument("--exclude", action="append", default=[], help="Glob pattern to exclude (repeatable)")
    sd_p.add_argument(
        "--marker", default=suppression_debt.DEFAULT_MARKER,
        help=f'Substring in the commit message that marks it AI-assisted '
             f'(default: "{suppression_debt.DEFAULT_MARKER}")'
    )
    sd_p.add_argument(
        "--stale-days", type=int, default=suppression_debt.DEFAULT_STALE_DAYS,
        help=f"Age in days after which a blanket suppression is flagged stale "
             f"(default: {suppression_debt.DEFAULT_STALE_DAYS})"
    )
    sd_p.add_argument("--format", choices=["text", "json"], default="text")
    sd_p.add_argument("--output", "-o", help="Write the report to a file instead of stdout")


def _add_fix_subparser(sub):
    fix_p = sub.add_parser(
        "fix",
        help="Auto-fix the deterministic style/correctness rules that have a single correct rewrite "
             "(trailing-whitespace, f-string-no-placeholder, comparison-to-none/true, redundant-else, "
             "bare-except, tab-indent, unused-import, mutable-default-arg, lost-exception-context, "
             "unsafe-yaml-load, future-import-order)"
    )
    fix_p.add_argument("path", nargs="?", default=".", help="Repo/directory root to fix (default: .)")
    fix_p.add_argument("--config", help="Path to a .codequality.toml/.json config file")
    fix_p.add_argument("--exclude", action="append", default=[], help="Glob pattern to exclude (repeatable)")
    fix_p.add_argument("--no-generic", action="store_true", help="Only analyze Python files")
    fix_p.add_argument(
        "--dry-run", action="store_true",
        help="Preview changes as a unified diff without writing any files"
    )
    fix_p.add_argument(
        "--rules", metavar="RULE",
        help="Comma-separated list of rules to fix (default: all fixable rules). "
             "Choices: trailing-whitespace, f-string-no-placeholder, comparison-to-none, "
             "comparison-to-true, redundant-else, bare-except, tab-indent, unused-import, "
             "mutable-default-arg, lost-exception-context, unsafe-yaml-load, future-import-order",
    )


def _add_explain_subparser(sub):
    explain_p = sub.add_parser(
        "explain", help="Explain a rule symbol (as shown in issue output), or list all rules"
    )
    explain_p.add_argument("rule", nargs="?", help="Rule symbol to explain, e.g. mutable-default-arg")
    explain_p.add_argument("--list", action="store_true", dest="list_rules", help="List every rule with its category")
    explain_p.add_argument("--format", choices=["text", "json"], default="text")


def cmd_annotation_coverage(args):
    """Handle `codequality annotation-coverage`: type-annotation coverage report."""
    root = os.path.abspath(args.path)
    result = annotation_coverage.compute(
        root,
        exclude=args.exclude,
        min_coverage=args.min_coverage,
        include_dunders=args.include_dunders,
    )
    if args.format == "json":
        text = json.dumps(result, indent=2)
    else:
        text = annotation_coverage.render_text(result)
    _emit(text, args.output)
    return 0


def cmd_compare(args):
    """Handle `codequality compare`: delta between two scan JSON reports."""
    for path in (args.before, args.after):
        if not os.path.isfile(path):
            print(f"error: file not found: {path}", file=sys.stderr)
            return 2
    try:
        before = report_compare.load_report(args.before)
        after = report_compare.load_report(args.after)
    except (OSError, json.JSONDecodeError) as e:
        print(f"error: could not read report: {e}", file=sys.stderr)
        return 2

    delta = report_compare.compare(before, after)
    if args.format == "json":
        text = json.dumps(delta, indent=2)
    else:
        text = report_compare.render_text(delta, args.tolerance)
    _emit(text, args.output)
    return 1 if report_compare.is_regression(delta, args.tolerance) else 0


def cmd_init(args):
    """Handle `codequality init`: scaffold config and CI workflow."""
    root = os.path.abspath(args.path)
    results = project_init.init(
        root,
        fail_under=args.fail_under,
        config_only=args.config_only,
        ci_only=args.ci_only,
        force=args.force,
    )
    print(project_init.render_text(results, root))
    return 0


def cmd_suppression_debt(args):
    """Handle `codequality suppression-debt`: age blanket suppression comments."""
    root = os.path.abspath(args.path)
    if not is_git_repo(root):
        print(f"error: {root} is not a git repository", file=sys.stderr)
        return 2
    try:
        entries = suppression_debt.compute(
            root, marker=args.marker, stale_days=args.stale_days, exclude=args.exclude
        )
    except GitError as e:
        print(f"error: git failed: {e}", file=sys.stderr)
        return 2
    if args.format == "json":
        text = json.dumps(entries, indent=2)
    else:
        text = suppression_debt.render_text(entries, args.stale_days)
    _emit(text, args.output)
    return 0


def cmd_fix(args):
    """Handle `codequality fix`: apply mechanical style rewrites in-place."""
    from codequality.fixer import FIXABLE_RULES, fix_issues, render_text

    root = os.path.abspath(args.path)
    config = _load_config(args, root)

    if args.rules:
        requested = {r.strip() for r in args.rules.split(",")}
        unknown = requested - FIXABLE_RULES
        if unknown:
            print(f"error: unknown rule(s): {', '.join(sorted(unknown))}", file=sys.stderr)
            print(f"Fixable rules: {', '.join(sorted(FIXABLE_RULES))}", file=sys.stderr)
            return 2
        active_rules = requested
    else:
        active_rules = FIXABLE_RULES

    file_metrics = scan_repo(root, config)
    score_result = compute_scores(file_metrics, config)
    summary = build_summary(file_metrics, score_result, "scan", root)

    fixable = [i for i in summary["issues"] if i.get("symbol") in active_rules]
    if not fixable:
        print("No fixable issues found.")
        return 0

    results = fix_issues(root, fixable, dry_run=args.dry_run)
    print(render_text(results, dry_run=args.dry_run))
    return 0


def cmd_explain(args):
    """Handle `codequality explain`: rule lookup, returns the process exit code."""
    from codequality.rules import RULES, all_rules

    if args.list_rules or not args.rule:
        if args.format == "json":
            print(json.dumps(RULES, indent=2, sort_keys=True))
        else:
            width = max(len(s) for s in RULES)
            current_category = None
            for symbol, entry in all_rules():
                if entry["category"] != current_category:
                    current_category = entry["category"]
                    print(f"\n[{current_category}]")
                scope = "" if entry["scope"] == "scan" else f"  (via `codequality {entry['scope']}`)"
                print(f"  {symbol:<{width}}  {entry['description']}{scope}")
        return 0

    entry = RULES.get(args.rule)
    if entry is None:
        matches = [s for s in sorted(RULES) if args.rule in s]
        print(f"Unknown rule: {args.rule}", file=sys.stderr)
        if matches:
            print("Did you mean: " + ", ".join(matches), file=sys.stderr)
        return 1
    if args.format == "json":
        print(json.dumps({args.rule: entry}, indent=2))
    else:
        emitted_by = "scan / diff" if entry["scope"] == "scan" else f"codequality {entry['scope']}"
        print(args.rule)
        print(f"  category:    {entry['category']}")
        print(f"  emitted by:  {emitted_by}")
        print(f"  {entry['description']}")
    return 0


def build_parser():
    """Construct the argparse parser for every subcommand."""
    parser = argparse.ArgumentParser(
        prog="codequality", description="Deterministic, programmatic code quality scanner."
    )
    parser.add_argument("--version", action="version", version=f"codequality {__version__}")
    sub = parser.add_subparsers(dest="command", required=True)

    _add_scan_diff_subparsers(sub)
    _add_grade_subparser(sub)
    _add_setup_grade_subparser(sub)
    _add_trend_subparser(sub)
    _add_baseline_subparser(sub)
    _add_churn_subparser(sub)
    _add_edit_distance_subparser(sub)
    _add_commit_lint_subparser(sub)
    _add_scaffold_subparser(sub)
    _add_mutation_subparser(sub)
    _add_flakiness_subparser(sub)
    _add_pipeline_subparser(sub)
    _add_hallucination_rate_subparser(sub)
    _add_complexity_trend_subparser(sub)
    _add_api_diff_subparser(sub)
    _add_complexity_regression_subparser(sub)
    _add_dependency_check_subparser(sub)
    _add_dependency_risk_subparser(sub)
    _add_compliance_subparser(sub)
    _add_pr_comment_subparser(sub)
    _add_orphaned_config_subparser(sub)
    _add_hotspots_subparser(sub)
    _add_complexity_coverage_risk_subparser(sub)
    _add_ownership_subparser(sub)
    _add_todo_age_subparser(sub)
    _add_env_check_subparser(sub)
    _add_history_secrets_subparser(sub)
    _add_large_files_subparser(sub)
    _add_config_drift_subparser(sub)
    _add_migration_check_subparser(sub)
    _add_feature_flags_subparser(sub)
    _add_arch_conformance_subparser(sub)
    _add_ai_report_subparser(sub)
    _add_dead_code_confidence_subparser(sub)
    _add_conventions_subparser(sub)
    _add_config_check_subparser(sub)
    _add_annotation_coverage_subparser(sub)
    _add_compare_subparser(sub)
    _add_init_subparser(sub)
    _add_suppression_debt_subparser(sub)
    _add_fix_subparser(sub)
    _add_explain_subparser(sub)

    return parser


def _load_config(args, root):
    overrides = {"exclude": args.exclude} if args.exclude else {}
    if getattr(args, "no_generic", False):
        overrides["include_generic_languages"] = False
    if getattr(args, "include_generated", False):
        overrides["include_generated"] = True
    if getattr(args, "check_imports", False):
        overrides["check_imports"] = True
    if getattr(args, "check_types", False):
        overrides["check_types"] = True
    if getattr(args, "check_coverage", False):
        overrides["check_coverage"] = True
    if getattr(args, "test_command", None):
        overrides["test_command"] = args.test_command
    if getattr(args, "cross_project_dup", False):
        overrides["duplication_index"] = {
            "cross_project": True,
            "project_id": getattr(args, "dup_project_id", None) or root,
            "index_path": getattr(args, "dup_index", None),
        }
    config = Config.load(root, explicit_path=args.config, overrides=overrides)
    if args.exclude:
        config.exclude = list(set(config.exclude) | set(args.exclude))
    return config


def _render(summary, fmt):
    if fmt == "json":
        return render_json(summary)
    if fmt == "markdown":
        return render_markdown(summary)
    if fmt == "sarif":
        return render_sarif(summary)
    if fmt == "badge":
        return render_badge(summary)
    if fmt == "gitlab":
        return render_gitlab(summary)
    if fmt == "html":
        return render_html(summary)
    return render_text(summary, use_color=sys.stdout.isatty())


def _emit(text, output_path):
    if output_path:
        with open(output_path, "w", encoding="utf-8") as f:
            f.write(text + "\n")
    else:
        print(text)


def cmd_scan(args):
    """Handle `codequality scan`: full-repo scan, returns the process exit code."""
    root = os.path.abspath(args.path)
    config = _load_config(args, root)
    fail_under = args.fail_under if args.fail_under is not None else config.fail_under

    file_metrics = scan_repo(root, config, jobs=args.jobs)
    if args.baseline:
        baseline_mod.apply(file_metrics, baseline_mod.load(args.baseline))
    score_result = compute_scores(file_metrics, config)
    summary = build_summary(file_metrics, score_result, "scan", root, fail_under=fail_under, fail_on=args.fail_on)

    if args.record_history:
        append_entry(args.record_history, summary)

    _emit(_render(summary, args.format), args.output)
    return 0 if summary["threshold"]["passed"] else 1


def _grade_one(target, args):
    try:
        result = grade.grade_target(target, ref=args.ref, jobs=args.jobs,
                                  timeout=args.timeout or (1800 if args.history else 300),
                                  exclude=args.exclude, cache=args.cache,
                                  history=args.history, vulns=args.vulns, ci_status=args.ci_status)
        result["target"] = grade.redact(result["target"])
        if result.get("summary"):
            result["summary"]["root"] = result["target"]
        return result
    except Exception as e:  # one broken repo must not abort the whole batch
        error = str(e) if isinstance(e, grade.GradeError) else f"{type(e).__name__}: {e}"
        return {"target": grade.redact(target), "commit": None, "summary": None, "error": grade.redact(error)}


def _grade_exit_code(results, args, failures):
    """2 if any repo failed to grade, 1 if any gate is unmet, else 0."""
    if any(r.get("error") for r in results):
        return 2
    summaries = [r["summary"] for r in results if r["summary"]]
    low = args.fail_under is not None and any(s["overall"]["score"] < args.fail_under for s in summaries)
    # Letters sort the right way round: "F" > "A".
    low = low or (args.min_grade is not None and any(s["overall"]["grade"] > args.min_grade for s in summaries))
    return 1 if low or failures else 0


def _grade_outputs(results, previous, args):
    """Print the results and write whatever files were asked for."""
    for path in filter(None, (args.output, args.save, args.trend_file, args.chart)):
        os.makedirs(os.path.dirname(os.path.abspath(path)), exist_ok=True)
    text = grade_report.RENDERERS[args.format](results)
    if args.format == "text":
        if args.why or len(results) == 1:
            text += "\n" + grade_report.render_next_steps(results)
        text += grade_report.render_stale(results) and "\n" + grade_report.render_stale(results)
        if args.top > 0:
            text += "\n" + grade_report.render_top_findings(results, args.top)
        if previous is not None:
            text += "\n\n" + grade_report.render_changes(results, previous)
    if args.format == "markdown" and previous is not None:
        text += "\n\n```\n" + grade_report.render_changes(results, previous) + "\n```"
    if args.digest:
        text = grade_report.render_digest(results, previous)
    _emit(text, args.output)
    if args.save:
        grade.save_results(results, args.save)
    if args.badges:
        grade.write_badges(results, args.badges)
    if args.trend_file:
        grade_trend.record(results, args.trend_file)
        if args.chart:
            with open(args.chart, "w", encoding="utf-8") as f:
                f.write(grade_trend.render_chart(grade_trend.load(args.trend_file)))
    if args.brief:
        for path in grade.write_briefs(results, args.brief, args.brief_files):
            print(f"wrote {path}", file=sys.stderr)


def _grade_targets(args):
    targets = list(args.targets)
    if args.targets_file:
        targets += grade.read_targets(args.targets_file)
    if args.owner:
        listed = grade.list_owner_repos(args.owner, args.limit, forks=args.include_forks,
                                        archived=args.include_archived)
        if len(listed) >= args.limit:
            print(f"warning: stopped at --limit {args.limit}; {args.owner} may have more repos", file=sys.stderr)
        targets += listed
    return list(dict.fromkeys(targets))


def _surviving(pool, targets, args):
    """A result per target, finishing the rest in this process if a worker is killed
    (usually for running out of memory).
    """
    count = 0
    try:
        for result in (pool.map if pool else map)(_grade_one, targets, [args] * len(targets)):
            count += 1
            yield result
    except BrokenProcessPool:
        print("warning: a worker process died; continuing one repo at a time", file=sys.stderr)
        for target in targets[count:]:
            yield _grade_one(target, args)


def _grade_all(targets, args):
    """Grade every target, in parallel across repos when --repo-jobs > 1."""
    pool = None
    if args.repo_jobs > 1 and len(targets) > 1:
        args.jobs = 1  # don't nest process pools
        pool = ProcessPoolExecutor(max_workers=args.repo_jobs)
    graded = []
    try:
        for number, result in enumerate(_surviving(pool, targets, args), start=1):
            if len(targets) > 1:
                print(f"[{number}/{len(targets)}] {grade.redact(result['target'])}", file=sys.stderr)
            graded.append(result)
    finally:
        if pool:
            pool.shutdown()
    return graded


def _gaming_failures(targets, base=None):
    found = []
    for target in filter(os.path.isdir, targets):
        try:
            found += [f"{target}: {sign}" for sign in grade.gaming_signs(target, base=base)]
        except grade.GradeError as e:
            found.append(f"{target}: could not check changes: {e}")
    for message in found:
        print(f"gaming: {message}", file=sys.stderr)
    return found


def cmd_grade(args):
    """Handle `codequality grade`: clone, grade and rank one or more repos."""
    try:
        targets = _grade_targets(args)
        # Read before grading, so --save can overwrite the same file.
        previous = grade.load_results(args.compare) if args.compare else None
    except grade.GradeError as e:
        print(f"error: {e}", file=sys.stderr)
        return 2
    if args.chart and not args.trend_file:
        print("error: --chart needs --trend-file", file=sys.stderr)
        return 2
    if not targets:
        print("error: give at least one repo, or --owner with repos to list", file=sys.stderr)
        return 2

    results = grade.rank(_grade_all(targets, args), by=args.sort)
    for r in results:
        for warning in r.get("warnings", []):
            print(f"warning: {r['target']}: {warning}", file=sys.stderr)
    _grade_outputs(results, previous, args)
    failures = grade.unmet(results, args.require)
    for message in failures:
        print(f"unmet: {message}", file=sys.stderr)
    if args.check_gaming:
        failures += _gaming_failures(targets, args.gaming_base)
    return _grade_exit_code(results, args, failures)


def cmd_diff(args):
    """Handle `codequality diff`: git-diff-scoped scan, returns the process exit code."""
    root = os.path.abspath(args.path)
    config = _load_config(args, root)
    fail_under = args.fail_under if args.fail_under is not None else config.fail_under

    if not is_git_repo(root):
        print(f"error: {root} is not a git repository (diff mode requires git)", file=sys.stderr)
        return 2

    base, auto_head = args.base, None
    if base is None:
        base, auto_head = resolve_default_base(root)
    head = args.head if args.head is not None else auto_head

    try:
        changed_files = get_changed_files(base, head, root)
    except GitError as e:
        print(f"error: git diff failed: {e}", file=sys.stderr)
        return 2

    if not changed_files:
        print(f"No changed files between {base} and {head or 'working tree'}.")
        return 0

    task_description = args.task_description if args.task_description is not None else get_last_commit_subject(root)
    file_metrics = scan_changed(root, config, changed_files, base=base, task_description=task_description, jobs=args.jobs)
    if args.baseline:
        baseline_mod.apply(file_metrics, baseline_mod.load(args.baseline))
    score_result = compute_scores(file_metrics, config)
    diff_info = {
        "base": base,
        "head": head,
        "changed_files": sorted(changed_files.keys()),
        "changed_lines_count": sum(len(v) for v in changed_files.values()),
    }
    summary = build_summary(file_metrics, score_result, "diff", root, diff_info=diff_info, fail_under=fail_under, fail_on=args.fail_on)

    _emit(_render(summary, args.format), args.output)
    return 0 if summary["threshold"]["passed"] else 1


def cmd_trend(args):
    """Handle `codequality trend`: render the score history recorded via --record-history."""
    if not os.path.isfile(args.history_file):
        print(f"error: history file not found: {args.history_file}", file=sys.stderr)
        return 2
    entries = read_entries(args.history_file)
    text = json.dumps(entries, indent=2) if args.format == "json" else render_trend_text(entries)
    _emit(text, args.output)
    return 0


def cmd_baseline(args):
    """Handle `codequality baseline`: snapshot current issue counts per (file, symbol)."""
    root = os.path.abspath(args.path)
    config = _load_config(args, root)
    file_metrics = scan_repo(root, config)
    baseline_mod.save(args.output, file_metrics)
    total_issues = sum(len(fm.issues) for fm in file_metrics)
    print(f"Wrote baseline with {total_issues} existing issue(s) across {len(file_metrics)} file(s) to {args.output}")
    return 0


def cmd_churn(args):
    """Handle `codequality churn`: AI-assisted vs. human commit rework rates."""
    root = os.path.abspath(args.path)
    if not is_git_repo(root):
        print(f"error: {root} is not a git repository", file=sys.stderr)
        return 2
    try:
        counts = churn.compute(root, marker=args.marker, window_days=args.window_days, since=args.since)
    except GitError as e:
        print(f"error: git log failed: {e}", file=sys.stderr)
        return 2
    text = json.dumps(counts, indent=2) if args.format == "json" else churn.render_text(counts, args.window_days)
    _emit(text, args.output)
    return 0


def cmd_edit_distance(args):
    """Handle `codequality edit-distance`: how much of AI-assisted vs. human
    commits' added lines are still there at HEAD, unchanged.
    """
    root = os.path.abspath(args.path)
    if not is_git_repo(root):
        print(f"error: {root} is not a git repository", file=sys.stderr)
        return 2
    try:
        counts = edit_distance.compute(root, marker=args.marker, since=args.since)
    except GitError as e:
        print(f"error: git failed: {e}", file=sys.stderr)
        return 2
    text = json.dumps(counts, indent=2) if args.format == "json" else edit_distance.render_text(counts)
    _emit(text, args.output)
    return 0


def cmd_commit_lint(args):
    """Handle `codequality commit-lint`: deterministic commit-subject quality rules."""
    root = os.path.abspath(args.path)
    if not is_git_repo(root):
        print(f"error: {root} is not a git repository", file=sys.stderr)
        return 2
    try:
        result = commit_lint.compute(root, marker=args.marker, since=args.since, strict=args.strict)
    except GitError as e:
        print(f"error: git log failed: {e}", file=sys.stderr)
        return 2
    text = json.dumps(result, indent=2) if args.format == "json" else commit_lint.render_text(result, args.strict)
    _emit(text, args.output)
    return 0


def cmd_scaffold_properties(args):
    """Handle `codequality scaffold-properties`: report + generate Hypothesis stubs."""
    root = os.path.abspath(args.path)
    config = _load_config(args, root)
    files = discover_files(root, config.exclude, include_generic=False)
    python_files = [rel for rel, lang in files if lang == "python"]

    existing = property_scaffold.scan_existing_property_tests(root, python_files)
    candidates = property_scaffold.find_candidates(root, python_files, limit=args.max)

    with open(args.output, "w", encoding="utf-8") as f:
        f.write(property_scaffold.render_stub_file(candidates))

    existing_count = sum(existing.values())
    files_note = f" (in {len(existing)} file(s))" if existing else ""
    print(f"Existing @given-decorated property tests found: {existing_count}{files_note}")
    print(f"Candidate functions without property tests: {len(candidates)}")
    print(f"Wrote {len(candidates)} stub(s) to {args.output}")
    return 0


def cmd_mutation(args):
    """Handle `codequality mutation`: mutmut kill-rate, the trust signal
    for whether a test suite actually asserts behavior.
    """
    root = os.path.abspath(args.path)
    if not mutation.AVAILABLE:
        print("error: mutmut is not installed (uv pip install codequality[mutation])", file=sys.stderr)
        return 2
    if not mutation.is_configured(root):
        print(mutation.SETUP_HINT, file=sys.stderr)
        return 2
    stats = mutation.run(root)
    if stats is None:
        print("error: mutmut did not produce results", file=sys.stderr)
        return 2
    if args.format == "json":
        text = json.dumps({**stats, "mutation_score": mutation.mutation_score(stats)}, indent=2)
    else:
        text = mutation.render_text(stats)
    _emit(text, args.output)
    return 0


def cmd_flakiness(args):
    """Handle `codequality flakiness`: rerun the repo's own test suite
    --runs times and report tests whose pass/fail/error result isn't
    stable across runs. Same "runs the target repo's own code" trust
    boundary as --check-coverage/mutation -- its own explicit subcommand,
    never folded into scan/diff, and never a required opt-in flag beyond
    just invoking it.
    """
    root = os.path.abspath(args.path)
    result = flakiness.run(root, test_command=args.test_command, runs=args.runs)
    text = json.dumps(result, indent=2) if args.format == "json" else flakiness.render_text(result)
    _emit(text, args.output)
    return 0


def cmd_pipeline(args):
    """Handle `codequality pipeline`: run the configured external steps
    (format/lint/test/... -- see the `[pipeline]` config table) in order,
    then codequality's own scan, as one combined report + exit code.
    """
    root = os.path.abspath(args.path)
    config = _load_config(args, root)
    fail_under = args.fail_under if args.fail_under is not None else config.fail_under

    try:
        result = pipeline.run(
            root, config, fail_under=fail_under, continue_on_failure=args.continue_on_failure
        )
    except pipeline.PipelineError as e:
        print(f"error: {e}", file=sys.stderr)
        return 2

    text = json.dumps(pipeline.to_dict(result), indent=2) if args.format == "json" else pipeline.render_text(result)
    _emit(text, args.output)
    return 0 if result.passed else 1


def cmd_hallucination_rate(args):
    """Handle `codequality hallucination-rate`: AI-assisted vs. human
    attribution of --check-imports/--check-types findings, per 1,000 LOC.
    """
    if not args.check_imports and not args.check_types:
        print("error: hallucination-rate requires --check-imports and/or --check-types", file=sys.stderr)
        return 2
    root = os.path.abspath(args.path)
    if not is_git_repo(root):
        print(f"error: {root} is not a git repository", file=sys.stderr)
        return 2
    config = _load_config(args, root)
    try:
        counts = hallucination_metrics.compute(root, config, marker=args.marker)
    except GitError as e:
        print(f"error: git failed: {e}", file=sys.stderr)
        return 2
    text = json.dumps(counts, indent=2) if args.format == "json" else hallucination_metrics.render_text(counts)
    _emit(text, args.output)
    return 0


def cmd_complexity_trend(args):
    """Handle `codequality complexity-trend`: `snapshot` appends one run's
    per-function complexity to a JSONL file; `show` reports the biggest
    complexity increases between the earliest and most recent snapshot.
    """
    if args.ct_mode == "snapshot":
        root = os.path.abspath(args.path)
        config = _load_config(args, root)
        entry = complexity_trend.snapshot(root, config)
        complexity_trend.append_snapshot(args.output, entry)
        commit = entry["commit"] or "unknown"
        print(f"Wrote snapshot of {len(entry['functions'])} function(s) at commit {commit} to {args.output}")
        return 0

    if not os.path.isfile(args.snapshot_file):
        print(f"error: snapshot file not found: {args.snapshot_file}", file=sys.stderr)
        return 2
    snapshots = complexity_trend.read_snapshots(args.snapshot_file)
    rows = complexity_trend.diff_report(snapshots, top_n=args.top)
    text = json.dumps(rows, indent=2) if args.format == "json" else complexity_trend.render_text(rows)
    _emit(text, args.output)
    return 0


def cmd_dependency_check(args):
    """Handle `codequality dependency-check`: purely structural consistency
    checks on dependency manifests -- no network access, ever, so this
    never asks "is there a newer version," only "are these declarations
    internally consistent." See codequality/dependency_check.py.
    """
    root = os.path.abspath(args.path)
    issues = dependency_check.check(root)
    if args.format == "json":
        text = json.dumps([i.to_dict() for i in issues], indent=2)
    else:
        text = dependency_check.render_text(issues)
    _emit(text, args.output)
    return 0


def cmd_dependency_risk(args):
    """Handle `codequality dependency-risk`: Python-import usage count x
    dependency_check's own structural risk flags -- purely local signals,
    NOT staleness/CVE detection. See codequality/dependency_risk.py.
    """
    root = os.path.abspath(args.path)
    config = _load_config(args, root)
    rows = dependency_risk.compute(root, config)
    if args.format == "json":
        text = json.dumps(rows[: args.top], indent=2)
    else:
        text = dependency_risk.render_text(rows, top_n=args.top)
    _emit(text, args.output)
    return 0


def cmd_compliance(args):
    """Handle `codequality compliance`: group security-category findings from
    a normal scan/diff run by CWE/OWASP. See codequality/compliance.py.
    """
    root = os.path.abspath(args.path)
    config = _load_config(args, root)

    if args.base is not None:
        if not is_git_repo(root):
            print(f"error: {root} is not a git repository (--base requires git)", file=sys.stderr)
            return 2
        try:
            changed_files = get_changed_files(args.base, None, root)
        except GitError as e:
            print(f"error: git diff failed: {e}", file=sys.stderr)
            return 2
        file_metrics = scan_changed(root, config, changed_files, base=args.base)
    else:
        file_metrics = scan_repo(root, config)

    issues = [i.to_dict() for i in all_issues(file_metrics)]
    compliance_report = compliance.build_report(issues)
    text = json.dumps(compliance_report, indent=2) if args.format == "json" else compliance.render_text(compliance_report)
    _emit(text, args.output)
    return 0


def cmd_pr_comment(args):
    """Handle `codequality pr-comment`: post diff findings as inline GitHub
    PR review comments. Dry-run by default; --post makes the API call. See
    codequality/pr_comment.py.
    """
    root = os.path.abspath(args.path)
    config = _load_config(args, root)

    if not is_git_repo(root):
        print(f"error: {root} is not a git repository", file=sys.stderr)
        return 2

    try:
        owner, repo = args.repo.split("/", 1) if args.repo else pr_comment.get_repo_info()
        pr_info = pr_comment.get_pr_info(args.pr)
    except pr_comment.PrCommentError as e:
        print(f"error: gh command failed: {e}", file=sys.stderr)
        return 2

    base, head = f"origin/{pr_info['base_ref']}", pr_info["commit_id"]
    try:
        changed_files = get_changed_files(base, head, root)
    except GitError as e:
        print(
            f"error: git diff failed: {e} (do you have '{base}' and PR commit '{head}' fetched locally? "
            "try `git fetch origin`)",
            file=sys.stderr,
        )
        return 2

    if not changed_files:
        print(f"No changed files between {base} and {head}.")
        return 0

    file_metrics = scan_changed(root, config, changed_files, base=base)
    issues = [i.to_dict() for i in all_issues(file_metrics)]
    comments, dropped = pr_comment.build_review_comments(issues, changed_files, max_comments=args.max_comments)

    if not comments:
        print("No in-diff findings to comment on.")
        return 0

    summary_body = f"codequality found {len(comments)} issue(s) on changed lines"
    if dropped:
        summary_body += f" ({dropped} more in-diff finding(s) not shown -- raise --max-comments to include them)"

    if not args.post:
        print(f"Dry run -- would post {len(comments)} comment(s) to {owner}/{repo}#{args.pr} (commit {head[:12]}):\n")
        for c in comments:
            print(f"  {c['path']}:{c['line']}  {c['body']}")
        if dropped:
            print(f"\n  ...and {dropped} more in-diff finding(s) not shown (raise --max-comments)")
        print("\nRe-run with --post to actually post this review.")
        return 0

    try:
        pr_comment.post_review(owner, repo, args.pr, head, comments, summary_body=summary_body)
    except pr_comment.PrCommentError as e:
        print(f"error: failed to post review: {e}", file=sys.stderr)
        return 2

    print(f"Posted {len(comments)} comment(s) to {owner}/{repo}#{args.pr}.")
    return 0


def cmd_orphaned_config(args):
    """Handle `codequality orphaned-config`: flags CI workflows/docker-
    compose files/Makefiles that reference a local path that no longer
    exists. Purely structural (existence check only) -- see
    codequality/orphaned_config.py.
    """
    root = os.path.abspath(args.path)
    issues = orphaned_config.check(root)
    if args.format == "json":
        text = json.dumps([i.to_dict() for i in issues], indent=2)
    else:
        text = orphaned_config.render_text(issues)
    _emit(text, args.output)
    return 0


def cmd_large_files(args):
    """Handle `codequality large-files`: flag tracked files that are
    oversized or binary -- reads `git ls-tree -r -l HEAD` only, no source
    parsing. See codequality/large_files.py.
    """
    root = os.path.abspath(args.path)
    if not is_git_repo(root):
        print(f"error: {root} is not a git repository", file=sys.stderr)
        return 2
    config = _load_config(args, root)
    issues = large_files.check(root, config, max_size_mb=args.max_size_mb)
    if args.format == "json":
        text = json.dumps([i.to_dict() for i in issues], indent=2)
    else:
        text = large_files.render_text(issues)
    _emit(text, args.output)
    return 0


def cmd_api_diff(args):
    """Handle `codequality api-diff`: public API comparison between two
    arbitrary git refs -- unlike `diff`'s breaking-signature-change check,
    not scoped to the working tree/one base folded into a scoring run.
    """
    root = os.path.abspath(args.path)
    if not is_git_repo(root):
        print(f"error: {root} is not a git repository", file=sys.stderr)
        return 2
    try:
        result = api_diff.compare(root, args.from_ref, args.to_ref)
    except GitError as e:
        print(f"error: git failed: {e}", file=sys.stderr)
        return 2
    text = api_diff.render_json(result) if args.format == "json" else api_diff.render_text(result)
    _emit(text, args.output)
    return 1 if result["issues"] else 0


def cmd_complexity_regression(args):
    """Handle `codequality complexity-regression`: per-function complexity
    comparison between two arbitrary git refs -- the `api-diff`-style
    generalization of `diff`'s always-on complexity-regression check,
    usable against any two points in history, not just the current diff.
    """
    root = os.path.abspath(args.path)
    if not is_git_repo(root):
        print(f"error: {root} is not a git repository", file=sys.stderr)
        return 2
    try:
        result = complexity_regression_diff.compare(root, args.from_ref, args.to_ref, threshold=args.threshold)
    except GitError as e:
        print(f"error: git failed: {e}", file=sys.stderr)
        return 2
    text = (
        complexity_regression_diff.render_json(result) if args.format == "json"
        else complexity_regression_diff.render_text(result)
    )
    _emit(text, args.output)
    return 1 if result["issues"] else 0


def cmd_hotspots(args):
    """Handle `codequality hotspots`: cross per-file complexity with git
    change frequency (see codequality/hotspots.py) to rank the files most
    worth a closer look first.
    """
    root = os.path.abspath(args.path)
    if not is_git_repo(root):
        print(f"error: {root} is not a git repository", file=sys.stderr)
        return 2
    config = _load_config(args, root)
    rows = hotspots.compute(root, config, since=args.since)[: args.top]
    text = json.dumps(rows, indent=2) if args.format == "json" else hotspots.render_text(rows, top_n=args.top)
    _emit(text, args.output)
    return 0


def cmd_complexity_coverage_risk(args):
    """Handle `codequality complexity-coverage-risk`: cross per-file
    complexity with whether a matching test file exists at all (see
    codequality/complexity_coverage_risk.py) to rank files by what's most
    worth writing a test for first.
    """
    root = os.path.abspath(args.path)
    config = _load_config(args, root)
    rows = complexity_coverage_risk.compute(root, config)
    if args.format == "json":
        text = json.dumps(rows[: args.top], indent=2)
    else:
        text = complexity_coverage_risk.render_text(rows, top_n=args.top)
    _emit(text, args.output)
    return 0


def cmd_ownership(args):
    """Handle `codequality ownership`: per-file single-identity line
    concentration (bus factor) plus AI-assisted line fraction, both via
    `git blame`.
    """
    root = os.path.abspath(args.path)
    if not is_git_repo(root):
        print(f"error: {root} is not a git repository", file=sys.stderr)
        return 2
    try:
        entries = ownership.compute(root, marker=args.marker, threshold=args.threshold)
    except GitError as e:
        print(f"error: git failed: {e}", file=sys.stderr)
        return 2
    text = json.dumps(entries, indent=2) if args.format == "json" else ownership.render_text(entries, args.threshold)
    _emit(text, args.output)
    return 0


def cmd_todo_age(args):
    """Handle `codequality todo-age`: age every TODO/FIXME/XXX/HACK marker
    via git blame, grouped by AI-assisted vs. human introducing commit.
    """
    root = os.path.abspath(args.path)
    if not is_git_repo(root):
        print(f"error: {root} is not a git repository", file=sys.stderr)
        return 2
    try:
        todos = todo_age.compute(root, marker=args.marker, stale_days=args.stale_days)
    except GitError as e:
        print(f"error: git failed: {e}", file=sys.stderr)
        return 2
    if args.format == "json":
        groups = todo_age.summarize(todos)
        text = json.dumps({"ai": groups["ai"], "human": groups["human"], "todos": todos}, indent=2)
    else:
        text = todo_age.render_text(todos, args.stale_days)
    _emit(text, args.output)
    return 0


def cmd_conventions(args):
    """Handle `codequality conventions`: learn the repo's own dominant
    conventions and report deviating files (see codequality/conventions.py).
    Report-only -- always exits 0 on success.
    """
    root = os.path.abspath(args.path)
    config = _load_config(args, root)
    result = conventions.compute(root, config)
    text = conventions.render_json(result) if args.format == "json" else conventions.render_text(result)
    _emit(text, args.output)
    return 0


def cmd_env_check(args):
    """Handle `codequality env-check`: env vars referenced in code vs. env
    vars documented in .env.example/README.md, flagged in either
    direction -- see codequality/env_check.py.
    """
    root = os.path.abspath(args.path)
    config = _load_config(args, root)
    issues = env_check.check(root, config)
    if args.format == "json":
        text = json.dumps([i.to_dict() for i in issues], indent=2)
    else:
        text = env_check.render_text(issues)
    _emit(text, args.output)
    return 0


def cmd_history_secrets(args):
    """Handle `codequality history-secrets`: hardcoded-secret-looking lines
    ever added by any commit, including ones since removed from HEAD --
    the case a plain scan/diff can never catch since both only look at the
    current working tree.
    """
    root = os.path.abspath(args.path)
    if not is_git_repo(root):
        print(f"error: {root} is not a git repository", file=sys.stderr)
        return 2
    max_commits = None if args.all_commits else args.max_commits
    try:
        hits = history_secrets.scan(root, since=args.since, max_commits=max_commits)
    except GitError as e:
        print(f"error: git failed: {e}", file=sys.stderr)
        return 2
    text = json.dumps(hits, indent=2) if args.format == "json" else history_secrets.render_text(hits)
    _emit(text, args.output)
    return 1 if hits else 0


def cmd_ai_report(args):
    """Handle `codequality ai-report`: one dashboard rolling up churn,
    edit-distance, commit-lint, and (opt-in) hallucination-rate --
    a pure aggregation of those four existing AI-vs-human metrics, no new
    detection logic of its own (see codequality/ai_report.py).
    """
    root = os.path.abspath(args.path)
    if not is_git_repo(root):
        print(f"error: {root} is not a git repository", file=sys.stderr)
        return 2
    config = _load_config(args, root)
    try:
        result = ai_report.compute(root, config, marker=args.marker, since=args.since)
    except GitError as e:
        print(f"error: git failed: {e}", file=sys.stderr)
        return 2
    text = json.dumps(result, indent=2) if args.format == "json" else ai_report.render_text(result)
    _emit(text, args.output)
    return 0


def cmd_dead_code_confidence(args):
    """Handle `codequality dead-code-confidence`: age every cross-file
    dead-code/unused-method finding (see
    codequality/analyzers/dead_code_ast.py) via git blame, and label how
    safe each looks to remove.
    """
    root = os.path.abspath(args.path)
    if not is_git_repo(root):
        print(f"error: {root} is not a git repository", file=sys.stderr)
        return 2
    config = _load_config(args, root)
    try:
        results = dead_code_confidence.compute(root, config, stale_days=args.stale_days)
    except GitError as e:
        print(f"error: git failed: {e}", file=sys.stderr)
        return 2
    text = (
        json.dumps(results, indent=2) if args.format == "json"
        else dead_code_confidence.render_text(results, args.stale_days)
    )
    _emit(text, args.output)
    return 0


def cmd_config_drift(args):
    """Handle `codequality config-drift`: flags key-set mismatches across
    sibling per-environment config files. Purely structural (key names
    only, values are never read into the report) -- see
    codequality/config_drift.py.
    """
    root = os.path.abspath(args.path)
    issues = config_drift.check(root)
    if args.format == "json":
        text = json.dumps([i.to_dict() for i in issues], indent=2)
    else:
        text = config_drift.render_text(issues)
    _emit(text, args.output)
    return 0


def cmd_migration_check(args):
    """Handle `codequality migration-check`: flags Django/Alembic/raw-SQL
    migrations that can't be rolled back. Never executes a migration or
    connects to a database -- see codequality/migration_check.py.
    """
    root = os.path.abspath(args.path)
    issues = migration_check.check(root)
    if args.format == "json":
        text = json.dumps([i.to_dict() for i in issues], indent=2)
    else:
        text = migration_check.render_text(issues)
    _emit(text, args.output)
    return 0


def cmd_feature_flags(args):
    """Handle `codequality feature-flags`: ages every flag-looking
    reference/definition via git blame -- see codequality/feature_flags.py.
    """
    root = os.path.abspath(args.path)
    if not is_git_repo(root):
        print(f"error: {root} is not a git repository", file=sys.stderr)
        return 2
    try:
        occurrences = feature_flags.compute(root, stale_days=args.stale_days, exclude=args.exclude)
    except GitError as e:
        print(f"error: git failed: {e}", file=sys.stderr)
        return 2
    if args.format == "json":
        groups = feature_flags.summarize(occurrences)
        text = json.dumps({"flags": groups, "occurrences": occurrences}, indent=2)
    else:
        text = feature_flags.render_text(occurrences, args.stale_days)
    _emit(text, args.output)
    return 0


def cmd_arch_conformance(args):
    """Handle `codequality arch-conformance`: config-driven import-direction
    check across declared layers. No-op without [architecture].layers
    configured -- see codequality/arch_conformance.py.
    """
    root = os.path.abspath(args.path)
    config = _load_config(args, root)
    issues = arch_conformance.check(root, config)
    if args.format == "json":
        text = json.dumps([i.to_dict() for i in issues], indent=2)
    else:
        text = arch_conformance.render_text(issues)
    _emit(text, args.output)
    return 0


def cmd_config_check(args):
    """Handle `codequality config-check`: validate a config file for
    unknown keys, wrong types, and contradictory settings.
    """
    import json as _json
    root = os.path.abspath(args.path)
    path, issues = config_validate.validate(root=root, explicit_path=getattr(args, "config", None))
    if args.format == "json":
        text = _json.dumps(
            {"config_file": path, "issues": [i.to_dict() for i in issues]}, indent=2
        )
    else:
        text = config_validate.render_text(path, issues)
    _emit(text, args.output)
    errors = [i for i in issues if i.severity == "error"]
    return 1 if errors else 0


_COMMANDS = {
    "annotation-coverage": cmd_annotation_coverage,
    "compare": cmd_compare,
    "init": cmd_init,
    "suppression-debt": cmd_suppression_debt,
    "fix": cmd_fix,
    "explain": cmd_explain,
    "scan": cmd_scan,
    "grade": cmd_grade,
    "setup-grade": cmd_setup_grade,
    "diff": cmd_diff,
    "trend": cmd_trend,
    "baseline": cmd_baseline,
    "churn": cmd_churn,
    "edit-distance": cmd_edit_distance,
    "commit-lint": cmd_commit_lint,
    "scaffold-properties": cmd_scaffold_properties,
    "mutation": cmd_mutation,
    "flakiness": cmd_flakiness,
    "pipeline": cmd_pipeline,
    "hallucination-rate": cmd_hallucination_rate,
    "complexity-trend": cmd_complexity_trend,
    "api-diff": cmd_api_diff,
    "complexity-regression": cmd_complexity_regression,
    "dependency-check": cmd_dependency_check,
    "dependency-risk": cmd_dependency_risk,
    "compliance": cmd_compliance,
    "pr-comment": cmd_pr_comment,
    "orphaned-config": cmd_orphaned_config,
    "hotspots": cmd_hotspots,
    "complexity-coverage-risk": cmd_complexity_coverage_risk,
    "ownership": cmd_ownership,
    "todo-age": cmd_todo_age,
    "env-check": cmd_env_check,
    "history-secrets": cmd_history_secrets,
    "large-files": cmd_large_files,
    "config-drift": cmd_config_drift,
    "migration-check": cmd_migration_check,
    "feature-flags": cmd_feature_flags,
    "arch-conformance": cmd_arch_conformance,
    "ai-report": cmd_ai_report,
    "dead-code-confidence": cmd_dead_code_confidence,
    "conventions": cmd_conventions,
    "config-check": cmd_config_check,
}


def main(argv=None):
    """CLI entrypoint; returns the process exit code."""
    parser = build_parser()
    args = parser.parse_args(argv)
    handler = _COMMANDS.get(args.command)
    if handler is None:
        parser.print_help()
        return 2
    try:
        return handler(args)
    except KeyboardInterrupt:
        return 130


if __name__ == "__main__":
    raise SystemExit(main())
