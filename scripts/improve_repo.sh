#!/usr/bin/env bash
# Grade a repo, have Claude Code work through the fix brief, then re-grade.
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

echo "== Before"
cq grade "$repo" --brief "$work/brief"

(cd "$repo" && claude -p --permission-mode acceptEdits --setting-sources user --strict-mcp-config \
  < "$work/brief/"*.md)

echo "== After"
cq grade "$repo"
git -C "$repo" status --short
echo "Review with: git -C $repo diff"
