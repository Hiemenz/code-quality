#!/usr/bin/env bash
# Grade all of an owner's repos and report what changed since the last run.
# Posts to Slack when SLACK_WEBHOOK_URL is set, otherwise prints.
#
#   scripts/weekly_digest.sh <github-owner> [state-dir]
#
# Weekly from cron (Mondays at 08:00):
#   0 8 * * 1 SLACK_WEBHOOK_URL=... /path/to/scripts/weekly_digest.sh <owner>
set -euo pipefail

owner=${1:?usage: weekly_digest.sh <github-owner> [state-dir]}
state=${2:-$HOME/.local/state/codequality}
here=$(cd "$(dirname "$0")/.." && pwd)
mkdir -p "$state"
rm -f "$state/new.json" "$state/digest.txt"

compare=()
[ -f "$state/last.json" ] && compare=(--compare "$state/last.json")

status=0
PYTHONPATH="$here" python3 -m codequality grade --owner "$owner" --limit 500 --repo-jobs 4 \
  --cache "$state/cache" --digest "${compare[@]}" --save "$state/new.json" \
  --trend-file "$state/trend.jsonl" --chart "$state/trend.html" \
  --output "$state/digest.txt" || status=$?
[ -f "$state/new.json" ] || exit "$status"

if [ -n "${SLACK_WEBHOOK_URL:-}" ]; then
  python3 - "$state/digest.txt" <<'PY'
import json, os, sys, urllib.request
with open(sys.argv[1], encoding="utf-8") as f:
    body = json.dumps({"text": f.read()}).encode()
request = urllib.request.Request(os.environ["SLACK_WEBHOOK_URL"], body, {"Content-Type": "application/json"})
urllib.request.urlopen(request, timeout=30)
PY
else
  cat "$state/digest.txt"
fi
# Only now: a failed post is retried against the same baseline next time.
mv "$state/new.json" "$state/last.json"
exit "$status"
