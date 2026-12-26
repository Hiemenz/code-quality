"""`codequality setup-grade`: add a grade badge and pull request comment to a
repo. Writes files only; committing and pushing them is up to you.
"""

import os
import re
import subprocess

WORKFLOW_PATH = os.path.join(".github", "workflows", "code-quality-grade.yml")
_PACKAGE = "git+https://github.com/Hiemenz/code-quality.git"
_REMOTE_RE = re.compile(r"github\.com[:/]([\w.-]+)/([\w.-]+?)(\.git)?/?$")

# Branch names reach the shell through env vars, never through ${{ }} in `run`.
_WORKFLOW = """name: Code quality grade

on:
  push:
  pull_request:

jobs:
  badge:
    if: github.event_name == 'push' && github.ref_name == github.event.repository.default_branch
    runs-on: ubuntu-latest
    permissions:
      contents: write
    steps:
      - uses: actions/checkout@v4
      - uses: astral-sh/setup-uv@v6
      - name: Grade and publish the badge to the `badges` branch
        run: |
          uvx --from __PACKAGE__ codequality grade . --badges "$RUNNER_TEMP/badges"
          git config user.name "github-actions[bot]"
          git config user.email "41898282+github-actions[bot]@users.noreply.github.com"
          git switch --orphan badges
          cp "$RUNNER_TEMP/badges/repo.json" grade.json
          git add grade.json
          git commit -m "Update code quality badge"
          git push --force origin badges

  pull-request:
    if: github.event_name == 'pull_request'
    runs-on: ubuntu-latest
    permissions:
      contents: read
      pull-requests: write
    steps:
      - uses: actions/checkout@v4
        with:
          fetch-depth: 0
      - uses: astral-sh/setup-uv@v6
      - name: Compare the grade with the base branch
        env:
          BASE: ${{ github.base_ref }}
          GH_TOKEN: ${{ github.token }}
          NUMBER: ${{ github.event.pull_request.number }}
        run: |
          git worktree add "$RUNNER_TEMP/base" "origin/$BASE"
          (cd "$RUNNER_TEMP/base" && uvx --from __PACKAGE__ codequality grade . --save "$RUNNER_TEMP/base.json")
          uvx --from __PACKAGE__ codequality grade . --compare "$RUNNER_TEMP/base.json" \\
            --format markdown --output "$RUNNER_TEMP/grade.md"
          cat "$RUNNER_TEMP/grade.md" >> "$GITHUB_STEP_SUMMARY"
          marker='<!-- codequality-grade -->'
          { echo "$marker"; cat "$RUNNER_TEMP/grade.md"; } > "$RUNNER_TEMP/comment.md"
          # Pull requests from forks get a read-only token; the summary above still shows.
          comments="repos/$GITHUB_REPOSITORY/issues"
          id=$(gh api "$comments/$NUMBER/comments" --paginate \\
            --jq ".[] | select(.body | startswith(\\"$marker\\")) | .id" | head -n 1) || true
          if [ -n "$id" ]; then
            gh api -X PATCH "$comments/comments/$id" -F body=@"$RUNNER_TEMP/comment.md" >/dev/null || true
          else
            gh api "$comments/$NUMBER/comments" -F body=@"$RUNNER_TEMP/comment.md" >/dev/null || true
          fi
""".replace("__PACKAGE__", _PACKAGE)


def github_slug(root):
    """(owner, repo) from the `origin` remote, or None."""
    result = subprocess.run(["git", "-C", root, "remote", "get-url", "origin"], capture_output=True, text=True)
    match = _REMOTE_RE.search(result.stdout.strip()) if result.returncode == 0 else None
    return (match.group(1), match.group(2)) if match else None


def badge_markdown(owner, repo):
    raw = f"https://raw.githubusercontent.com/{owner}/{repo}/badges/grade.json"
    return f"![code quality](https://img.shields.io/endpoint?url={raw})"


def _add_badge(root, line):
    """Put `line` under the README's first heading; returns the file name."""
    name = next((n for n in sorted(os.listdir(root)) if n.lower() == "readme.md"), "README.md")
    path = os.path.join(root, name)
    if not os.path.exists(path) and any(n.lower().startswith("readme") for n in os.listdir(root)):
        return None  # another README format; the badge syntax here is Markdown
    lines = []
    if os.path.exists(path):
        with open(path, encoding="utf-8", newline="") as f:
            lines = f.read().splitlines(keepends=True)
    if any(line in existing for existing in lines):
        return None
    title = lines[0].lstrip("\ufeff") if lines else ""
    underlined = len(lines) > 1 and set(lines[1].strip()) in ({"="}, {"-"})
    at = 2 if underlined else 1 if title.startswith("#") else 0
    eol = "\r\n" if lines and lines[0].endswith("\r\n") else "\n"
    lines[at:at] = [(eol if at else "") + line + eol + eol]
    with open(path, "w", encoding="utf-8", newline="") as f:
        f.write("".join(lines))
    return name


def setup(root, force=False):
    """Write the workflow and badge into `root`; returns the changed paths."""
    slug = github_slug(root)
    if slug is None:
        raise ValueError(f"{root} has no GitHub `origin` remote")
    workflow = os.path.join(root, WORKFLOW_PATH)
    if os.path.exists(workflow) and not force:
        raise ValueError(f"{WORKFLOW_PATH} already exists (use --force to replace it)")
    os.makedirs(os.path.dirname(workflow), exist_ok=True)
    with open(workflow, "w", encoding="utf-8") as f:
        f.write(_WORKFLOW)
    readme = _add_badge(root, badge_markdown(*slug))
    return [WORKFLOW_PATH] + ([readme] if readme else [])
