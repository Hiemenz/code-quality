#!/usr/bin/env bash
# Grade a repo, have Claude Code work through the fix brief, then re-grade.
# ROUNDS=3 TARGET=B repeats until the grade is reached or the score stops rising.
# Edits are left uncommitted in the clone for you to review; nothing is pushed.
#
#   scripts/improve_repo.sh owner/repo [work-dir]
#
# Meant for repos you trust: the agent reads their contents. Project settings,
# hooks and MCP servers from the repo are not loaded, and with only
# acceptEdits granted the agent can edit files but not run the repo's code
# (unless your own user settings allow it).
set -euo pipefail

target=${1:?usage: improve_repo.sh owner/repo|git-url [work-dir]}
work=${2:-$(mktemp -d "${TMPDIR:-/tmp}/codequality-improve-XXXXXX")}

case $target in
  https://*|ssh://*|git@*|file://*) url=$target ;;
  *) url="https://github.com/$target.git" ;;
esac

mkdir -p "$work"
work=$(cd "$work" && pwd)
repo="$work/repo"
here=$(cd "$(dirname "$0")/.." && pwd)
cq() { PYTHONPATH="$here" python3 -m codequality "$@"; }

git clone --quiet -c core.symlinks=false -- "$url" "$repo"

# ROUNDS caps agent passes; TARGET stops early once that letter is reached.
rounds=${ROUNDS:-1}
goal=${TARGET:-A}
score_of() { python3 -c 'import json,sys; print(json.load(open(sys.argv[1]))[0]["summary"]["overall"]["score"])' "$1"; }

rm -rf "$work/brief"
echo "== Before"
cq grade "$repo" --brief "$work/brief" --save "$work/before.json"

previous=$(score_of "$work/before.json")
for ((round = 1; round <= rounds; round++)); do
  if cq grade "$repo" --min-grade "$goal" >/dev/null; then
    echo "Reached grade $goal."
    break
  fi
  echo "== Round $round of $rounds"
  (cd "$repo" && claude -p --permission-mode acceptEdits --setting-sources user --strict-mcp-config \
    < "$work/brief/"*.md)
  cq grade "$repo" --compare "$work/before.json" --save "$work/after.json" --brief "$work/brief" --check-gaming \
    || { echo "Stopping: see the messages above." >&2; exit 1; }
  current=$(score_of "$work/after.json")
  if python3 -c 'import sys; sys.exit(float(sys.argv[1]) > float(sys.argv[2]))' "$current" "$previous"; then
    echo "No further improvement."
    break
  fi
  previous=$current
done

git -C "$repo" status --short
echo "Review with: git -C $repo diff"
