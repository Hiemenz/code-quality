# Changelog

All notable changes to this project are documented here. The format is
based on [Keep a Changelog](https://keepachangelog.com/en/1.1.0/), and the
project follows semantic versioning.

## [Unreleased]

### Added

- `codequality grade` grades and ranks repos by `owner/repo`, git URL,
  directory or `--owner`, using one fixed profile (the target's config and
  inline suppressions are ignored; unmeasured coverage is left out).
  `--brief` writes a fix list per repo, and `scripts/improve_repo.sh` has
  Claude Code work through it and re-grades.
- `grade` options for batches (`--targets-file`, `--repo-jobs`, `--cache`,
  `--timeout`), reporting (markdown/CSV/HTML, `--top`, `--compare`,
  `--badges`) and gating (`--min-grade`, `--require`, `--check-gaming`).
  `improve_repo.sh` can run several rounds (`ROUNDS`, `TARGET`).
- `grade` scores a `practices` category from tracked files (tests, README,
  CI, committed secrets and more). `scan` and `diff` are unchanged.
- `grade` says what to fix first (`--why`), notes likely third-party code,
  is less harsh on tiny repos, and has a `--digest` summary
  (`scripts/weekly_digest.sh`).
- `codequality setup-grade` adds a README badge and a pull request comment.

- `grade --history`, `--ci-status` and `--vulns` (all opt-in), a list of repos
  with no commits in two years, and `--trend-file`/`--chart`.

### Fixed

- `grade` hardening: credentials in clone URLs and control characters in file
  names are not printed; `--history` keeps full history with `--ref`;
  `--check-gaming` handles staged files and can check commits
  (`--gaming-base`); fewer false practice findings (public certificates,
  dependency-free manifests, Rust tests); one failed worker, cache or output
  folder no longer loses a run.
- `history-secrets` now finds names such as `consumer_secret` and
  `access_token`, and survives non-UTF-8 diffs.
- Plain URLs, file names and header names are no longer reported as
  hardcoded secrets.
- `codequality fix` gains four AST-guided rules — twelve total, up from
  eight. Unlike the existing line-edit rules, these parse the file once
  and splice at exact node offsets, so a lookalike inside a string
  literal or comment can never be rewritten: `mutable-default-arg`
  (`def f(x=[])` → `def f(x=None)` plus an `if x is None: x = []` guard
  at the top of the body, after the docstring if there is one),
  `lost-exception-context` (append ` from err` to a raise that discards
  its handler's exception), `unsafe-yaml-load` (`yaml.load(x)` /
  `yaml.load(x, Loader=...)` → `yaml.safe_load(x)`), and
  `future-import-order` (move a misplaced `from __future__ import ...`
  above the other imports). A file with no AST-rule issues is never
  parsed, and one that doesn't parse skips only its AST-rule issues —
  its text-level fixes still apply.
- Go gets the same real security detection JavaScript/TypeScript has
  (with the `treesitter` extra installed): `weak-hash` for
  `crypto/md5`/`crypto/sha1`, `shell-true` for `exec.Command`/
  `exec.CommandContext` invoked with a shell binary, `sql-injection-risk`
  for `Query`/`Exec`/...`Context` calls built with `fmt.Sprintf`/`+`, and
  intraprocedural taint tracking into SQL sinks from `.FormValue`/
  `.PostFormValue`/`.Header.Get`/`.URL.Query().Get`/`os.Getenv`/
  `os.Args`. Same rule symbols/CWE tags as the Python and JS/TS checks,
  so `codequality compliance` and scoring need no registry changes
  (`codequality/analyzers/go_security.py`, `go_taint_flow.py`).
- `diff --check-coverage` now surfaces patch coverage as its own report
  section instead of only folding it into the Coverage category's 0-100
  score: a `Patch coverage: X% (N/M changed lines covered)` line plus a
  `file:44-51`-style listing of which changed lines the test suite
  doesn't reach, in `text`/`markdown`/`html`, and a `patch_coverage`
  object (`ratio`, `covered_lines`, `total_lines`, `uncovered`) in
  `--format json`.
- `codequality fix` gains three more auto-fixable rules: `bare-except`
  (`except:` → `except Exception:`), `tab-indent` (expand leading tabs to
  4 spaces), and `unused-import` (delete a top-level, single-name import
  statement) — eight rules total, up from five.
- Cross-file dead-code detection now runs on AST references instead of a
  whole-word regex (`analyzers/dead_code_ast.py`), so a name that merely
  appears inside a comment or string literal no longer suppresses a real
  finding. It also adds `unused-method`: a public class method never
  referenced as an attribute access anywhere in the repo.
- `scripts/scan_repos.py` — scan a set of external repos and render a
  cross-repo rule hit-rate comparison, for sanity-checking a new rule's
  false-positive rate against real-world code.
- `codequality explain <rule>` — look up any rule symbol from the terminal
  (`--list` enumerates all rules).
- `--format badge` on `scan`/`diff` — emits shields.io endpoint JSON so a
  repo can embed its live score as a README badge.
- `--jobs N` on `scan`/`diff` — parallel per-file analysis (deterministic:
  results are ordered the same regardless of worker count).
- `rule` field on JSON issue objects (duplicate of `symbol`, which stays
  for backward compatibility) so integrations can use the conventional
  field name.
- Pre-commit hooks (`.pre-commit-hooks.yaml`): `codequality-diff` and
  `codequality-scan` for use with the pre-commit framework.
- Composite GitHub Action (`action.yml`): one `uses:` line gets install +
  scan + PR diff gate + sticky score comment.
- Release workflow: version tags publish to PyPI via trusted publishing
  and create a GitHub release.
- CI now runs the test suite across Python 3.11 / 3.12 / 3.13 (previously
  only the self-scan ran in CI).

### Changed

- Minimum Python bumped to 3.11. The `>=3.9` claim was never actually
  functional: `tomllib` (pyproject parsing) and `sys.stdlib_module_names`
  (the hallucinated-stdlib-attribute check) require 3.11 and 3.10
  respectively, so several checks silently no-op'd on 3.9/3.10. Requiring
  3.11 keeps the tool dependency-free rather than adding a `tomli`
  backport.

### Changed

- PR score comments are now sticky: re-pushes update the existing comment
  instead of posting a new one per run.
- README split: per-subcommand references moved to `docs/`, README keeps
  the short version.

## [0.5.0] - 2026-07-13

Baseline for this changelog. Highlights of the 0.x line so far:

- `scan` and `diff` modes with text/JSON/markdown/SARIF/HTML output and
  `--fail-under` gating.
- 60+ deterministic checks across complexity, structure, duplication,
  documentation, style, security, correctness, and coverage categories.
- AI-authorship-aware analyses (hallucinated imports, edit-distance
  survival, rework rate) via git blame — no LLM calls.
- Standalone subcommands: hotspots, ownership, todo-age, history-secrets,
  dependency-check/risk, config-drift, migration-check, feature-flags,
  arch-conformance, mutation, flakiness, pipeline, and more.
- Baseline mode, suppression comments, generated-file auto-exclusion,
  repo-convention detection.
