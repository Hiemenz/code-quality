"""Repo-level practices for `codequality grade`: the things a reader checks
before the code itself (tests, README, CI, committed secrets, ...).

Only file names, sizes and a little text are inspected, and only files git
tracks, so ignored local files don't count. Each problem costs a fixed number
of points out of 100.
"""

import os
import re
import subprocess

from codequality.analyzers.base import Issue
from codequality.config import DEFAULT_IGNORE_DIRS
from codequality.property_scaffold import is_test_file

WEIGHT = 20
_LARGE_BYTES = 5 * 1024 * 1024
_MIN_README_LINES = 5
_SECRET_NAME_RE = re.compile(r"^(\.env(\.(local|prod|production))?|id_(rsa|dsa|ecdsa|ed25519)|.*\.(pem|p12|pfx)|"
                             r"credentials\.json|client_secret.*\.json)$")
_ARTIFACT_DIRS = {"node_modules", "__pycache__", "venv", ".venv", ".mypy_cache", ".pytest_cache"}
_TEST_RE = re.compile(r"(^|/)(tests?|__tests__|spec)/|(_test\.go|\.(test|spec)\.[jt]sx?|Test\.java)$")
_ASSERT_RE = re.compile(r"assert|expect\(|\bt\.(Error|Fatal)|should", re.IGNORECASE)
_SOURCE_EXTENSIONS = (".py", ".js", ".jsx", ".ts", ".tsx", ".go", ".rs", ".java", ".rb", ".php", ".c", ".cpp", ".cs")
# manifest -> lockfiles that pin it
_LOCKFILES = {
    "package.json": ("package-lock.json", "yarn.lock", "pnpm-lock.yaml", "bun.lockb", "bun.lock"),
    "pyproject.toml": ("uv.lock", "poetry.lock", "pdm.lock", "requirements.txt"),
    "Cargo.toml": ("Cargo.lock",),
    "go.mod": ("go.sum",),
}


def tracked_files(root):
    """Paths git tracks under `root`; every file if it isn't a git checkout."""
    result = subprocess.run(["git", "-C", root, "ls-files", "-z"], capture_output=True, text=True, errors="replace")
    if result.returncode == 0 and result.stdout:
        return [p for p in result.stdout.split("\0") if p]
    found = []
    for dirpath, dirnames, filenames in os.walk(root):
        dirnames[:] = [d for d in dirnames if d not in DEFAULT_IGNORE_DIRS]
        found += [os.path.relpath(os.path.join(dirpath, f), root) for f in filenames]
    return found


def _read(root, path):
    try:
        with open(os.path.join(root, path), encoding="utf-8", errors="replace") as f:
            return f.read(200_000)
    except OSError:
        return ""


def _has_real_test(root, files):
    """A test file that asserts something; an empty placeholder doesn't count."""
    return any(
        path.endswith(_SOURCE_EXTENSIONS) and (is_test_file(path) or _TEST_RE.search(path))
        and _ASSERT_RE.search(_read(root, path))
        or path.endswith(".rs") and "#[test]" in _read(root, path)
        for path in files
    )


def _missing_basics(root, files):
    """(symbol, points, severity, path, message) for things that should exist."""
    top = {p.lower(): p for p in files if "/" not in p}
    if not _has_real_test(root, files):
        yield "no-tests", 30, "error", ".", "No test file with assertions"
    readme = next((original for name, original in top.items() if name.startswith("readme")), None)
    if readme is None:
        yield "no-readme", 20, "warn", ".", "No README"
    elif len([line for line in _read(root, readme).splitlines() if line.strip()]) < _MIN_README_LINES:
        yield "thin-readme", 10, "warn", readme, f"README has under {_MIN_README_LINES} lines of text"
    if not any(p.startswith((".github/workflows/", ".circleci/")) or p in (".gitlab-ci.yml", "Jenkinsfile", ".travis.yml", "azure-pipelines.yml")
               for p in files):
        yield "no-ci", 15, "warn", ".", "No CI workflow"
    if not any(name.startswith(("license", "licence", "copying")) for name in top):
        yield "no-license", 5, "info", ".", "No license file"
    if ".gitignore" not in top:
        yield "no-gitignore", 5, "info", ".", "No .gitignore"


_DECLARES_RE = {
    "package.json": r'"(devD|peerD|optionalD|d)ependencies"\s*:\s*\{\s*"',
    "pyproject.toml": r"""(?m)^\s*(dependencies\s*=\s*\[\s*["']|\[tool\.poetry\.dependencies\])""",
    "Cargo.toml": r"(?m)^\[(dev-|build-)?dependencies",
    "go.mod": r"(?m)^require\b",
}


def _declares_dependencies(root, files, manifest):
    return any(re.search(_DECLARES_RE[manifest], _read(root, p)) for p in files if os.path.basename(p) == manifest)


def _committed_problems(root, files):
    """Things that are tracked but shouldn't be, or lack a companion."""
    secrets = [
        p for p in files if _SECRET_NAME_RE.match(os.path.basename(p))
        and (not p.endswith(".pem") or "PRIVATE KEY" in _read(root, p))
    ]
    if secrets:
        yield "committed-secret-file", 40, "error", secrets[0], f"{len(secrets)} secret-looking file(s) are tracked"
    artifacts = [p for p in files if _ARTIFACT_DIRS & set(p.split("/")[:-1])]
    if artifacts:
        yield "committed-artifacts", 15, "warn", artifacts[0], f"{len(artifacts)} generated or vendored files tracked"
    large = [p for p in files
             if os.path.isfile(os.path.join(root, p)) and os.path.getsize(os.path.join(root, p)) > _LARGE_BYTES]
    if large:
        yield "large-file", 10, "warn", large[0], f"{len(large)} tracked file(s) over 5 MB"
    names = {os.path.basename(p) for p in files}
    unpinned = [m for m, locks in _LOCKFILES.items() if m in names and not names & set(locks) and _declares_dependencies(root, files, m)]
    if unpinned:
        yield "no-lockfile", 10, "warn", unpinned[0], f"{', '.join(unpinned)} has no lockfile"


def check(root):
    """(score out of 100, issues) for the repo at `root`."""
    files = tracked_files(root)
    found = list(_missing_basics(root, files)) + list(_committed_problems(root, files))
    issues = [
        Issue(path, 1, "practices", severity, symbol, f"{message} (-{points} practice points)")
        for symbol, points, severity, path, message in found
    ]
    return max(0, 100 - sum(f[1] for f in found)), issues
