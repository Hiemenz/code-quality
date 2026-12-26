import argparse
import contextlib
import datetime
import io
import os
import subprocess
import tempfile
import unittest
import warnings
from unittest import mock

from codequality import cli, grade, grade_extras, grade_report, grade_setup, grade_trend, history_secrets, practices
from codequality.analyzers import secrets

CODE = "def run(x):\n    return eval(x)  # codequality: ignore\n"


def _write(root, name, text):
    with open(os.path.join(root, name), "w", encoding="utf-8") as f:
        f.write(text)


def _git_repo(root):
    for args in (["init", "-q"], ["add", "-A"], ["commit", "-qm", "init"]):
        subprocess.run(
            ["git", "-C", root, "-c", "user.name=t", "-c", "user.email=t@example.com",
             "-c", "commit.gpgsign=false"] + args,
            check=True, capture_output=True,
        )


def _sample(target="a/b", score=75.0, grade_letter="C"):
    return {"target": target, "commit": "f" * 40, "summary": {
        "overall": {"score": score, "grade": grade_letter},
        "categories": {"security": {"score": 40.0, "weight": 15}, "style": {"score": 90.0, "weight": 12}},
        "summary": {"files_analyzed": 3, "loc": 120},
        "issues": [{"file": "a.py", "line": 2, "severity": "error", "symbol": "dangerous-eval", "message": "eval"}],
    }}


class Base(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = tmp.name


class GradeTest(Base):
    Base = Base

    def test_target_cannot_silence_findings_or_run_code(self):
        marker = os.path.join(self.root, "ran")
        _write(self.root, "a.py", CODE)
        _write(self.root, "test_a.py", f"open({marker!r}, 'w').close()\n")
        _write(self.root, ".codequality.toml",
               'exclude = ["a.py"]\ncheck_coverage = true\ntest_command = "test_a"\n')
        summary = grade.grade_target(self.root, jobs=1)["summary"]
        self.assertIn("dangerous-eval", [i["symbol"] for i in summary["issues"]])
        self.assertNotIn("coverage", summary["categories"])
        self.assertFalse(os.path.exists(marker))

    def test_no_source_files_is_not_graded(self):
        _write(self.root, "notes.txt", "hello\n")
        result = grade.grade_target(self.root, jobs=1)
        self.assertIsNone(result["summary"])
        self.assertIn("not graded", grade_report.render_table([result]))

    def test_clones_url_and_writes_brief(self):
        _write(self.root, "a.py", CODE)
        _git_repo(self.root)
        result = grade.grade_target(f"file://{self.root}", jobs=1)
        self.assertEqual(len(result["commit"]), 40)
        with tempfile.TemporaryDirectory() as out:
            [path] = grade.write_briefs([result], out)
            with open(path, encoding="utf-8") as f:
                self.assertIn("dangerous-eval", f.read())

    def test_target_parsing(self):
        self.assertEqual(grade.clone_url("octo/repo"), "https://github.com/octo/repo.git")
        for bad in ("-oops/repo", "ext::sh -c id", "nonsense"):
            with self.assertRaises(grade.GradeError):
                grade.clone_url(bad)

    def test_failed_target_exits_2(self):
        out = os.path.join(self.root, "out.txt")
        self.assertEqual(cli.main(["grade", "nonsense", "-o", out]), 2)


class SyntaxWarningsAreSilencedTest(GradeTest.Base):
    def test_syntax_warnings_are_silenced(self):
        _write(self.root, "a.py", 'P = "\\s"\n')
        with warnings.catch_warnings(record=True) as seen:
            warnings.simplefilter("always")
            grade.grade_target(self.root, jobs=1)
        self.assertEqual([w for w in seen if issubclass(w.category, SyntaxWarning)], [])


class CrashInOneRepoIsReportedTest(GradeTest.Base):
    def test_crash_in_one_repo_is_reported(self):
        out = os.path.join(self.root, "out.txt")
        with mock.patch.object(grade, "grade_target", side_effect=RecursionError("deep")):
            self.assertEqual(cli.main(["grade", "a/b", "-o", out]), 2)
        with open(out, encoding="utf-8") as f:
            self.assertIn("RecursionError", f.read())


class DuplicateTargetsGradedOnceTest(GradeTest.Base):
    def test_duplicate_targets_graded_once(self):
        with mock.patch.object(grade, "grade_target", return_value={"target": "a/b", "summary": None}) as fake:
            cli.main(["grade", "a/b", "a/b", "-o", os.path.join(self.root, "o")])
        self.assertEqual(fake.call_count, 1)


class ProgressGoesToStderrTest(GradeTest.Base):
    def test_progress_goes_to_stderr(self):
        err = io.StringIO()
        with mock.patch.object(grade, "grade_target", side_effect=lambda t, **kw: {"target": t, "summary": None}):
            with contextlib.redirect_stderr(err):
                cli.main(["grade", "a/b", "c/d", "-o", os.path.join(self.root, "o")])
        self.assertIn("[2/2] c/d", err.getvalue())


class TargetsFileTest(GradeTest.Base):
    def test_targets_file(self):
        path = os.path.join(self.root, "t.txt")
        _write(self.root, "t.txt", "# mine\na/b\n\nc/d  # note\n")
        self.assertEqual(grade.read_targets(path), ["a/b", "c/d"])


class SlowGitTimesOutTest(GradeTest.Base):
    def test_slow_git_times_out(self):
        with mock.patch.object(grade.subprocess, "run", side_effect=subprocess.TimeoutExpired("git", 1)):
            with self.assertRaisesRegex(grade.GradeError, "timed out"):
                grade.grade_target("a/b", timeout=1)


class ForksAreOptInTest(GradeTest.Base):
    def test_forks_are_opt_in(self):
        with mock.patch.object(grade, "_run", return_value="[]") as run:
            grade.list_owner_repos("o", 5)
            self.assertIn("--source", run.call_args[0][0])
            grade.list_owner_repos("o", 5, forks=True)
            self.assertNotIn("--source", run.call_args[0][0])


class ArchivedAreOptInTest(GradeTest.Base):
    def test_archived_are_opt_in(self):
        with mock.patch.object(grade, "_run", return_value="[]") as run:
            grade.list_owner_repos("o", 5)
            self.assertIn("--no-archived", run.call_args[0][0])
            grade.list_owner_repos("o", 5, archived=True)
            self.assertNotIn("--no-archived", run.call_args[0][0])


class MarkdownFormatTest(GradeTest.Base):
    def test_markdown_format(self):
        text = grade_report.render_markdown([_sample()])
        self.assertIn("| C | 75.0 | ffffffff | a/b |", text)


class CsvFormatTest(GradeTest.Base):
    def test_csv_format(self):
        self.assertEqual(grade_report.render_csv([_sample()]).splitlines()[1], "C,75.0,ffffffff,a/b")


class HtmlIsEscapedTest(GradeTest.Base):
    def test_html_is_escaped(self):
        page = grade_report.render_html([_sample(target="<script>")])
        self.assertNotIn("<script>", page)
        self.assertIn("&lt;script&gt;", page)


class TableShowsWeakestCategoryTest(GradeTest.Base):
    def test_table_shows_weakest_category(self):
        self.assertIn("security 40", grade_report.render_table([_sample()]))


class SingleResultShowsSizeTest(GradeTest.Base):
    def test_single_result_shows_size(self):
        self.assertIn("3 files, 120 lines", grade_report.render_table([_sample()]))


class LanguagesAreCountedTest(GradeTest.Base):
    def test_languages_are_counted(self):
        _write(self.root, "a.py", CODE)
        summary = grade.grade_target(self.root, jobs=1)["summary"]
        self.assertEqual(list(summary["languages"]), ["python"])


class TopFindingsTest(GradeTest.Base):
    def test_top_findings(self):
        self.assertIn("a.py:2 dangerous-eval", grade_report.render_top_findings([_sample()], 1))


class SortByNameTest(GradeTest.Base):
    def test_sort_by_name(self):
        rows = [_sample("b/b", 10), _sample("A/a", 90)]
        self.assertEqual([r["target"] for r in grade.rank(rows, by="name")], ["A/a", "b/b"])
        self.assertEqual([r["target"] for r in grade.rank(rows)], ["b/b", "A/a"])


class GraderExcludeTest(GradeTest.Base):
    def test_grader_exclude(self):
        _write(self.root, "a.py", CODE)
        _write(self.root, "b.py", CODE)
        summary = grade.grade_target(self.root, jobs=1, exclude=["b.py"])["summary"]
        self.assertEqual(summary["summary"]["files_analyzed"], 1)


class MinGradeGateTest(GradeTest.Base):
    def test_min_grade_gate(self):
        for letter, code in (("B", 1), ("C", 0)):
            args = argparse.Namespace(fail_under=None, min_grade=letter)
            self.assertEqual(cli._grade_exit_code([_sample()], args, []), code)


class CategoryRequirementTest(GradeTest.Base):
    def test_category_requirement(self):
        self.assertEqual(len(grade.unmet([_sample()], [grade.parse_requirement("security=80")])), 1)
        self.assertEqual(grade.unmet([_sample()], [("style", 80.0)]), [])
        with self.assertRaises(argparse.ArgumentTypeError):
            grade.parse_requirement("nope=1")


class SaveAndLoadTest(GradeTest.Base):
    def test_save_and_load(self):
        path = os.path.join(self.root, "r.json")
        grade.save_results([_sample()], path)
        self.assertEqual(list(grade.load_results(path)), ["a/b"])
        with self.assertRaises(grade.GradeError):
            grade.load_results(path + ".missing")


class ChangesSinceLastRunTest(GradeTest.Base):
    def test_changes_since_last_run(self):
        text = grade_report.render_changes([_sample(score=80.0), _sample("c/d")], {"a/b": _sample(score=75.0)})
        self.assertIn("+5.0  C 75.0 -> C 80.0  a/b", text)
        self.assertIn("new  75.0  c/d", text)


class BadgesTest(GradeTest.Base):
    def test_badges(self):
        [path] = grade.write_badges([_sample()], self.root)
        with open(path, encoding="utf-8") as f:
            self.assertIn("75.0 (C)", f.read())


class CacheSkipsRescanTest(GradeTest.Base):
    def test_cache_skips_rescan(self):
        _write(self.root, "a.py", CODE)
        _git_repo(self.root)
        with tempfile.TemporaryDirectory() as cache:
            first = grade.grade_target(f"file://{self.root}", jobs=1, cache=cache)
            with mock.patch.object(grade, "scan_repo", side_effect=AssertionError("rescanned")):
                again = grade.grade_target(f"file://{self.root}", jobs=1, cache=cache)
        self.assertEqual(first["summary"]["overall"], again["summary"]["overall"])


class ParallelReposTest(GradeTest.Base):
    def test_parallel_repos(self):
        _write(self.root, "a.py", CODE)
        os.mkdir(os.path.join(self.root, "sub"))
        _write(os.path.join(self.root, "sub"), "b.py", CODE)
        out = os.path.join(self.root, "o")
        code = cli.main(["grade", self.root, os.path.join(self.root, "sub"), "--repo-jobs", "2", "-o", out])
        self.assertEqual(code, 0)
        with open(out, encoding="utf-8") as f:
            self.assertEqual(len(f.read().strip().splitlines()), 3)


class BriefFileLimitTest(GradeTest.Base):
    def test_brief_file_limit(self):
        result = _sample()
        result["summary"]["issues"].append(dict(result["summary"]["issues"][0], file="b.py"))
        self.assertIn("1 more files", grade.render_brief(result, max_files=1))


class PointsLostOrderTest(GradeTest.Base):
    def test_points_lost_order(self):
        [(first, lost), _] = grade.points_lost(_sample()["summary"])
        self.assertEqual(first, "security")
        self.assertAlmostEqual(lost, 60 * 15 / 27)


class DetectsTestCommandTest(GradeTest.Base):
    def test_detects_test_command(self):
        _write(self.root, "go.mod", "module x\n")
        self.assertEqual(grade.detect_test_commands(self.root), ["go test ./..."])


class DetectsGamingTest(GradeTest.Base):
    def test_detects_gaming(self):
        _write(self.root, "a.py", "x = 1\n")
        _write(self.root, "b.py", "y = 2\n")
        _git_repo(self.root)
        self.assertEqual(grade.gaming_signs(self.root), [])
        _write(self.root, "a.py", "x = 1  # codequality: ignore\n")
        os.remove(os.path.join(self.root, "b.py"))
        self.assertEqual(sorted(grade.gaming_signs(self.root)),
                         ["added suppression comments in a.py", "deleted b.py"])


class ImproveScriptParsesTest(GradeTest.Base):
    def test_improve_script_parses(self):
        script = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "scripts", "improve_repo.sh")
        self.assertEqual(subprocess.run(["bash", "-n", script]).returncode, 0)


class GamingPathWithSpaceTest(GradeTest.Base):
    def test_gaming_path_with_space(self):
        _write(self.root, "my file.py", "x = 1\n")
        _git_repo(self.root)
        _write(self.root, "my file.py", "x = 1  # codequality: ignore\n")
        self.assertEqual(grade.gaming_signs(self.root), ["added suppression comments in my file.py"])


class RealResultRendersInEveryFormatTest(GradeTest.Base):
    def test_real_result_renders_in_every_format(self):
        _write(self.root, "a.py", CODE)
        result = grade.grade_target(self.root, jobs=1)
        for name, render in grade_report.RENDERERS.items():
            self.assertIn("a", render([result]), name)
        self.assertIn("1 files, 2 lines", grade_report.render_table([result]))
        self.assertIn("dangerous-eval", grade_report.render_top_findings([result], 10))
        self.assertIn("costs", grade.render_brief(result))


class PracticesTest(Base):
    def test_bare_repo_and_committed_secret_are_flagged(self):
        _write(self.root, "a.py", "x = 1\n")
        _write(self.root, ".env", "K=v\n")
        score, issues = practices.check(self.root)
        symbols = {i.symbol for i in issues}
        self.assertTrue({"no-tests", "no-readme", "no-ci", "committed-secret-file"} <= symbols)
        self.assertEqual(score, 0)

    def test_ignored_files_do_not_count(self):
        _write(self.root, ".gitignore", ".env\n")
        _write(self.root, "a.py", "x = 1\n")
        _git_repo(self.root)
        _write(self.root, ".env", "K=v\n")
        self.assertNotIn("committed-secret-file", {i.symbol for i in practices.check(self.root)[1]})

    def test_empty_test_file_does_not_count(self):
        _write(self.root, "test_a.py", "")
        self.assertIn("no-tests", {i.symbol for i in practices.check(self.root)[1]})
        _write(self.root, "test_a.py", "assert True\n")
        self.assertNotIn("no-tests", {i.symbol for i in practices.check(self.root)[1]})

    def test_practices_lower_the_grade_and_lead_the_brief(self):
        _write(self.root, "a.py", '"""Doc."""\n')
        result = grade.grade_target(self.root, jobs=1)
        self.assertLess(result["summary"]["overall"]["score"], 90)
        self.assertIn("## Repo practices", grade.render_brief(result))


class SecretReferenceTest(unittest.TestCase):
    def test_pointers_are_not_secrets_but_keys_are(self):
        for value, name in [("https://a.example.com/oauth/token", "TOKEN_URL"), (".cache/token.json", "TOKEN_FILE"),
                            ("X-Auth-Token", "TOKEN_HEADER")]:
            self.assertTrue(secrets.is_reference(value, name), name)
        opaque = "a1b2c3d4e5" * 3
        for value, name in [(opaque, "access_token"), ("https://hooks.example.com/services/" + opaque, "token_url"),
                            ("https://user:pw@example.com", "password"), ("hunter2hunter2", "password")]:
            self.assertFalse(secrets.is_reference(value, name), value)


class TinyRepoTest(GradeTest.Base):
    def test_a_few_findings_do_not_zero_a_tiny_repo(self):
        _write(self.root, "a.py", "import os\nimport sys\n")
        summary = grade.grade_target(self.root, jobs=1)["summary"]
        self.assertGreater(summary["categories"]["style"]["score"], 80)


class CopyrightNoteTest(GradeTest.Base):
    def test_mostly_one_holder_is_noted(self):
        for n in range(5):
            _write(self.root, f"m{n}.py", "# Copyright 2004-2023 Acme Group.\nx = 1\n")
        self.assertIn("Acme Group", grade.grade_target(self.root, jobs=1)["summary"]["note"])


class NextStepsTest(GradeTest.Base):
    def test_biggest_wins_are_listed_first(self):
        _write(self.root, "a.py", "x = 1\n")
        result = grade.grade_target(self.root, jobs=1)
        steps = grade.next_steps(result["summary"])
        self.assertEqual(steps[0][1], "Add a test file with real assertions")
        self.assertIn("Next for", grade_report.render_next_steps([result]))


class SetupGradeTest(GradeTest.Base):
    def test_writes_workflow_and_badge_once(self):
        _write(self.root, "README.md", "# Demo\n\ntext\n")
        _git_repo(self.root)
        subprocess.run(["git", "-C", self.root, "remote", "add", "origin", "git@github.com:o/r.git"], check=True)
        self.assertEqual(len(grade_setup.setup(self.root)), 2)
        with open(os.path.join(self.root, "README.md"), encoding="utf-8") as f:
            text = f.read()
        self.assertTrue(text.startswith("# Demo\n\n![code quality]"))
        with self.assertRaises(ValueError):
            grade_setup.setup(self.root)
        self.assertEqual(grade_setup.setup(self.root, force=True), [grade_setup.WORKFLOW_PATH])


class DigestTest(unittest.TestCase):
    def test_reports_moves_and_new_secrets(self):
        new = _sample(score=60.0)
        new["summary"]["issues"].append({"file": "k.py", "symbol": "hardcoded-secret"})
        text = grade_report.render_digest([new], {"a/b": _sample(score=75.0)})
        self.assertIn("Worse:\n  -15.0 a/b", text)
        self.assertIn("a/b: k.py", text)
        self.assertIn("First run. 1 repos", grade_report.render_digest([new], None))

    def test_script_parses(self):
        script = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "scripts", "weekly_digest.sh")
        self.assertEqual(subprocess.run(["bash", "-n", script]).returncode, 0)


class HistoryTest(GradeTest.Base):
    def test_removed_compound_named_secret_is_found(self):
        _write(self.root, "auth.py", "consumer_secret = 'a1b2c3d4e5f6g7h8i9'\n")
        _git_repo(self.root)
        _write(self.root, "auth.py", "consumer_secret = None\n")
        subprocess.run(["git", "-C", self.root, "-c", "user.name=t", "-c", "user.email=t@example.com",
                        "-c", "commit.gpgsign=false", "commit", "-qam", "remove"], check=True)
        _write(self.root, "uv.lock", "token = 'a1b2c3d4e5f6g7h8i9'\n")
        subprocess.run(["git", "-C", self.root, "add", "-A"], check=True)
        subprocess.run(["git", "-C", self.root, "-c", "user.name=t", "-c", "user.email=t@example.com",
                        "-c", "commit.gpgsign=false", "commit", "-qm", "lock"], check=True)
        [hit] = history_secrets.scan(self.root)
        self.assertNotIn("a1b2c3d4e5f6g7h8i9", str(hit))
        summary = grade.grade_target(f"file://{self.root}", jobs=1, history=True)["summary"]
        self.assertIn("secret-in-history", [i["symbol"] for i in summary["issues"]])


class ExtrasTest(GradeTest.Base):
    def test_failing_ci_costs_points_once_per_workflow(self):
        _write(self.root, "a.py", "x = 1\n")
        summary = grade.grade_target(self.root, jobs=1)["summary"]
        before = summary["overall"]["score"]
        runs = '[{"id":1,"name":"ci","result":"failure"},{"id":1,"name":"ci","result":"success"}]'
        replies = [mock.Mock(returncode=0, stdout="main\n"), mock.Mock(returncode=0, stdout=runs)]
        with mock.patch.object(grade_extras.subprocess, "run", side_effect=replies):
            grade_extras.check_ci(summary, "o/r")
        self.assertEqual(summary["issues"][0]["symbol"], "ci-failing")
        self.assertLessEqual(summary["overall"]["score"], before)

    def test_pinned_packages_from_lockfiles(self):
        _write(self.root, "package-lock.json", '{"packages": {"": {}, "node_modules/a": {"version": "1.0.0"}}}')
        _write(self.root, "requirements.txt", "django==2.0\nflask>=1\n")
        self.assertEqual(grade_extras.pinned_packages(self.root), [("PyPI", "django", "2.0"), ("npm", "a", "1.0.0")])

    def test_lookup_failure_is_a_warning(self):
        _write(self.root, "a.py", "x = 1\n")
        with mock.patch.object(grade_extras, "query_osv", side_effect=OSError("offline")):
            result = grade.grade_target(self.root, jobs=1, vulns=True)
        self.assertIn("offline", result["warnings"][0])
        self.assertIsNotNone(result["summary"])


class StaleTest(unittest.TestCase):
    def test_old_repos_are_listed_apart(self):
        old = dict(_sample("o/old", 40.0), last_commit="2019-01-01")
        text = grade_report.render_stale([old, _sample("a/new", 80.0)])
        self.assertIn("2019-01-01  o/old", text)
        self.assertIn("1 active repos: 80.0", text)
        self.assertEqual(grade_report.render_stale([_sample()]), "")


class TrendTest(GradeTest.Base):
    def test_records_and_charts_one_point_per_day(self):
        path = os.path.join(self.root, "t.jsonl")
        for score, day in ((50.0, 1), (55.0, 1), (70.0, 8)):
            grade_trend.record([_sample("<a>", score)], path, today=datetime.date(2026, 1, day))
        series = grade_trend.load(path)
        self.assertEqual([s for _, s in series["<a>"]], [55.0, 70.0])
        page = grade_trend.render_chart(series)
        self.assertIn("&lt;a&gt;", page)
        self.assertIn("+15.0", page)


if __name__ == "__main__":
    unittest.main()
