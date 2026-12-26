"""Opt-in checks for `codequality grade` that need more than the checked-out
files: full git history, GitHub's CI results and the OSV vulnerability
database. Each adds findings to the `practices` category.
"""

import fnmatch
import json
import os
import subprocess
import urllib.request

from codequality import dependency_check, history_secrets
from codequality.practices import WEIGHT
from codequality.scorer import grade as letter_for

try:
    import tomllib
except ImportError:  # pragma: no cover - Python < 3.11
    tomllib = None

_OSV_URL = "https://api.osv.dev/v1/querybatch"
_OSV_BATCH = 500
_MAX_COMMITS = 2000


def add_finding(summary, symbol, points, severity, path, message):
    """Record a practices problem found after the main scoring, and take its
    points off the practices category and the overall score.
    """
    categories = summary["categories"]
    old = categories["practices"]["score"]
    new = max(0, old - points)
    categories["practices"]["score"] = new
    total = sum(c["weight"] for c in categories.values()) or 1
    overall = round(summary["overall"]["score"] - (old - new) * WEIGHT / total, 1)
    summary["overall"] = {"score": overall, "grade": letter_for(overall)}
    summary["issues"].insert(0, {
        "file": path, "line": 1, "category": "practices", "severity": severity,
        "symbol": symbol, "message": f"{message} (-{points} practice points)",
    })


def check_history(summary, root, exclude=()):
    """Secrets deleted from the files but still in git history."""
    shallow = subprocess.run(["git", "-C", root, "rev-parse", "--is-shallow-repository"], capture_output=True, text=True)
    if shallow.stdout.strip() == "true":
        raise ValueError("shallow clone, older commits are missing (git fetch --unshallow)")
    hits = history_secrets.scan(root, max_commits=_MAX_COMMITS)
    gone = sorted({(h["file"], h["commit"]) for h in hits if not h["still_in_head"]
                   and not any(fnmatch.fnmatch(h["file"], pattern) for pattern in exclude)})
    if gone:
        path, commit = gone[0]
        add_finding(summary, "secret-in-history", 30, "error", path,
                    f"{len(gone)} secret(s) removed from files but still in git history, e.g. commit {commit}; "
                    "revoke those keys")


def check_ci(summary, slug):
    """Fail if the newest finished run of any workflow on the default branch failed."""
    repo = subprocess.run(["gh", "api", f"repos/{slug}", "--jq", ".default_branch"], capture_output=True, text=True)
    if repo.returncode != 0:
        return
    runs = subprocess.run(
        ["gh", "api", f"repos/{slug}/actions/runs?branch={repo.stdout.strip()}&status=completed&per_page=30",
         "--jq", "[.workflow_runs[] | {id: .workflow_id, name: .name, result: .conclusion}]"],
        capture_output=True, text=True,
    )
    if runs.returncode != 0:
        return
    latest = {}
    for run in json.loads(runs.stdout or "[]"):  # newest first
        latest.setdefault(run["id"], run)
    failing = sorted(r["name"] for r in latest.values() if r["result"] in ("failure", "timed_out", "startup_failure"))
    if failing:
        add_finding(summary, "ci-failing", 15, "warn", ".github/workflows",
                    f"Latest run failed for: {', '.join(failing)}")


def _npm_lock(path):
    with open(path, encoding="utf-8") as f:
        packages = json.load(f).get("packages", {})
    for location, info in packages.items():
        if "node_modules/" in location and info.get("version"):
            yield "npm", location.rsplit("node_modules/", 1)[1], info["version"]


def _uv_lock(path):
    with open(path, "rb") as f:
        for package in tomllib.load(f).get("package", []):
            if "registry" in package.get("source", {}) and package.get("version"):
                yield "PyPI", package["name"], package["version"]


def pinned_packages(root):
    """Sorted (ecosystem, name, version) from lockfiles and exact pins."""
    found = set()
    for name, reader in (("package-lock.json", _npm_lock), ("uv.lock", _uv_lock)):
        path = os.path.join(root, name)
        if os.path.isfile(path):
            try:
                found.update(reader(path))
            except (OSError, ValueError, KeyError, AttributeError, TypeError):
                pass  # a malformed lockfile just contributes nothing
    for deps in dependency_check._collect_deps_by_section(root).values():
        for dep in deps:
            if dep.pinned:
                ecosystem = "npm" if dep.manifest.endswith(".json") else "PyPI"
                found.add((ecosystem, dep.raw_name, dep.spec.lstrip("=")))
    return sorted(found)


def query_osv(packages):
    """The (ecosystem, name, version) entries OSV lists a vulnerability for.
    Sends names and versions, nothing else.
    """
    vulnerable = []
    for start in range(0, len(packages), _OSV_BATCH):
        batch = packages[start:start + _OSV_BATCH]
        body = {"queries": [{"package": {"ecosystem": e, "name": n}, "version": v} for e, n, v in batch]}
        request = urllib.request.Request(_OSV_URL, json.dumps(body).encode(), {"Content-Type": "application/json"})
        with urllib.request.urlopen(request, timeout=60) as response:
            results = json.load(response)["results"]
        vulnerable += [package for package, result in zip(batch, results) if result.get("vulns")]
    return vulnerable


def check_vulnerabilities(summary, root):
    bad = query_osv(pinned_packages(root))
    if bad:
        listed = ", ".join(f"{name} {version}" for _, name, version in bad[:5])
        add_finding(summary, "vulnerable-dependency", 25, "error", ".",
                    f"{len(bad)} pinned package(s) with known vulnerabilities: {listed}")
