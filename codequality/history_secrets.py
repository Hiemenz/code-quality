"""Secrets that were ever committed, even if a later commit deleted the
line -- the case a plain `scan`/`diff` can never catch, since both only
ever look at the current working tree. Deleting a line doesn't remove it
from git's object history; the blob with the secret in it is still
reachable from every commit that had it, forever, unless the repo was
rewritten with something like `git filter-repo`/BFG.

Mechanically: stream one `git log -p` (newest-first, optionally bounded --
see `DEFAULT_MAX_COMMITS` below) and run the same
hardcoded-secret patterns as the other analyzers
(`codequality.analyzers.secrets.LOOSE_ASSIGN_RE`, which also matches names
like `consumer_secret`)
against only the lines that commit *added*. A secret
that was always there and never added within the scanned range doesn't
need re-flagging on every single commit that happened to touch the file.

For every hit, we also check whether that same secret value still appears
in the file at `HEAD`. If it doesn't, that's the headline finding of this
whole feature: a secret that's genuinely gone from the working tree today
but still sitting in a historical blob that `git clone` hands to anyone.

Performance tradeoff: reading a large repo's full history still takes time,
so `max_commits` defaults to `DEFAULT_MAX_COMMITS` (500, newest-first) --
pass `max_commits=None` (`--all-commits` on the CLI) to scan everything, or
`since` (a *ref*, `git log SINCE..HEAD` semantics, unlike the date-string
`--since` of `churn`/`edit-distance`/`commit-lint`) to bound the walk.
"""

import re
import subprocess
import tempfile

from codequality.analyzers.secrets import LOOSE_ASSIGN_RE, is_placeholder, is_reference
from codequality.git_utils import GitError, get_file_at_ref

DEFAULT_MAX_COMMITS = 500
_COMMIT_MARK = "\x01commit "
# Lockfiles are machine-written and full of hashes under token-like names.
_LOCKFILE_RE = re.compile(r"(^|/)(poetry\.lock|uv\.lock|Cargo\.lock|package-lock\.json|yarn\.lock|pnpm-lock\.yaml|go\.sum)$")
_HUNK_RE = re.compile(r"^@@ -\d+(?:,\d+)? \+(\d+)")


def _log_lines(cwd, since=None, max_commits=DEFAULT_MAX_COMMITS):
    """Stream one `git log -p` of commits reachable from HEAD, newest-first.
    One process for the whole walk: starting one per commit and file is far
    too slow on a large repo. Merges are diffed against their first parent.
    """
    args = ["git", "-c", "core.quotepath=false", "log", "-p", "-U0", "--no-color", "--no-ext-diff",
            "--no-textconv", "--diff-merges=first-parent", "--src-prefix=a/", "--dst-prefix=b/",
            f"--format={_COMMIT_MARK}%H"]
    if max_commits is not None:
        args += ["-n", str(max_commits)]
    if since:
        args.append(f"{since}..HEAD")
    with tempfile.TemporaryFile() as errors:
        with subprocess.Popen(args, cwd=cwd, stdout=subprocess.PIPE, stderr=errors) as process:
            for raw in process.stdout:
                yield raw.decode("utf-8", errors="replace").rstrip("\r\n")
        # A repo with no commits fails too, and has nothing to report; a bad
        # --since ref should be reported, not silently swallowed.
        if process.returncode != 0 and since:
            errors.seek(0)
            raise GitError(errors.read().decode("utf-8", errors="replace").strip())


def _added_lines(lines):
    """(commit sha, path, line number, text) for every line a commit added."""
    sha = path = None
    number, in_hunk = 0, False
    for line in lines:
        if line.startswith(_COMMIT_MARK):
            sha, path, in_hunk = line[len(_COMMIT_MARK):], None, False
        elif line.startswith("diff --git "):
            path, in_hunk = None, False
        elif not in_hunk and line.startswith("+++ "):
            target = line[4:].rstrip("\t")
            path = target[2:] if target.startswith("b/") else None
        elif line.startswith("@@ "):
            match = _HUNK_RE.match(line)
            number, in_hunk = int(match.group(1)) if match else 0, True
        elif in_hunk and path and line.startswith("+"):
            yield sha, path, number, line[1:]
            number += 1


def _secret_hits(lines):
    """[(sha, path, lineno, name, value), ...] for added lines that look like secrets."""
    for sha, path, number, text in _added_lines(lines):
        if _LOCKFILE_RE.search(path):
            continue
        m = LOOSE_ASSIGN_RE.search(text)
        if m and not is_placeholder(m.group(2)) and not is_reference(m.group(2), m.group(1)):
            yield sha, path, number, m.group(1), m.group(2)


def _redact(value):
    """Show just enough of a matched secret to recognize it again without
    printing the whole thing: first/last few characters, `...` between.
    Short values (where that would show everything anyway) are fully
    masked instead.
    """
    if len(value) <= 8:
        return "*" * len(value)
    return f"{value[:4]}...{value[-4:]}"


def _secret_hits_in_commit(cwd, sha):
    """[(path, lineno, name, value), ...] for every hardcoded-secret-looking
    line this commit *added* (not lines it merely touched/left alone).
    """
    added = parse_added_lines(diff_text_for_commit(cwd, sha))
    hits = []
    for path, linenos in added.items():
        content = get_file_at_ref(sha, path, cwd)
        if content is None:
            continue  # e.g. binary/decoding failure, or a since-renamed path
        lines = content.splitlines()
        for lineno in sorted(linenos):
            if lineno < 1 or lineno > len(lines):
                continue
            m = LOOSE_ASSIGN_RE.search(lines[lineno - 1])
            if m and not is_placeholder(m.group(2)) and not is_reference(m.group(2), m.group(1)):
                hits.append((path, lineno, m.group(1), m.group(2)))
    return hits


def _still_in_head(cwd, path, value, head_cache):
    if path not in head_cache:
        head_cache[path] = get_file_at_ref("HEAD", path, cwd)
    content = head_cache[path]
    return content is not None and value in content


def scan(root, since=None, max_commits=DEFAULT_MAX_COMMITS):
    """Every hardcoded-secret-looking line added by any scanned commit.

    Returns a list of dicts, newest-commit-first:
    `commit` (short sha), `file`, `line`, `name` (the matched keyword, e.g.
    "password"), `redacted` (the matched value with most of it masked --
    never the full secret), and `still_in_head` (False is the actionable
    finding: the secret is gone from the working tree but still reachable
    in history).
    """
    head_cache = {}
    return [
        {
            "commit": sha[:10],
            "file": path,
            "line": lineno,
            "name": name,
            "redacted": _redact(value),
            "still_in_head": _still_in_head(root, path, value, head_cache),
        }
        for sha, path, lineno, name, value in _secret_hits(_log_lines(root, since=since, max_commits=max_commits))
    ]


def _format_hit(h):
    return f"  {h['commit']}  {h['file']}:{h['line']}  {h['name']} = {h['redacted']}"


def _render_group(title, group_hits):
    """Lines for one group (title + one row per hit), or [] if the group is
    empty -- pulled out of `render_text` purely to keep that function's own
    branching low.
    """
    if not group_hits:
        return []
    return [title] + [_format_hit(h) for h in group_hits] + [""]


def render_text(hits, scanned_commits=None):
    """Render `scan()`'s hits as text, grouped by whether the secret is
    still present at HEAD. The "removed from HEAD but still in history"
    group is listed first since it's the actionable, non-obvious finding --
    the one a plain `scan`/`diff` can never catch on its own.
    """
    lines = ["Secrets in Git History", ""]
    if scanned_commits is not None:
        lines.append(f"Commits scanned: {scanned_commits}")
    if not hits:
        lines.append("No hardcoded-secret-looking lines found in any scanned commit's additions.")
        return "\n".join(lines)

    removed = [h for h in hits if not h["still_in_head"]]
    present = [h for h in hits if h["still_in_head"]]

    lines.append(
        f"Total: {len(hits)} finding(s) -- {len(removed)} removed from HEAD but still in history, "
        f"{len(present)} still present at HEAD"
    )
    lines.append("")
    lines.extend(_render_group(
        "=== Leaked in history, no longer in HEAD (still reachable via `git clone`/`git show`) ===", removed
    ))
    lines.extend(_render_group("=== Still present at HEAD (also flagged by a normal `scan`) ===", present))

    return "\n".join(lines).rstrip("\n")
