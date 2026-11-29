"""Selection against real recorded runs in a throwaway git project.

The scenario mirrors an agent loop: full run, edit, selected run recorded,
edit again, commit, more edits. The property under test is the one from
notes/anthropic-tia-scaling.md: evidence never goes stale without the
selector knowing, and a recorded partial run is credited exactly."""

from __future__ import annotations

from conftest import T_A, T_B, T_C


def test_clean_tree_selects_nothing_and_reports_evidence(recorded):
    sel = recorded.select()
    ev = sel["evidence"]
    assert sel["mode"] == "select" and sel["targets"] == [] and sel["n_total"] == 3
    assert ev["base_source"] == "evidence"
    assert ev["evidence_commits"] == [recorded.head()] and ev["commits_behind"] == 0
    assert ev["last_full_run"]["scope"] == "full" and ev["last_full_run"]["n_observed"] == 3
    assert ev["trees"] == [{"commit": recorded.head()[:8], "dirty": [], "unknown": [], "runs": [1]}]
    assert ev["warnings"] == [] and ev["tests_refreshed_since_full"] == 0


def test_function_change_selects_its_dependents(recorded):
    recorded.edit("pkg/mod.py", "return 2", "return 2 * 1")
    sel = recorded.select()
    assert sel["mode"] == "select"
    assert sel["targets"] == [T_C, T_B]
    assert sel["changed_functions"] == ["pkg/mod.py::b"]
    assert sel["selected"][T_B].startswith("touches changed function pkg/mod.py::b")
    assert sel["n_skipped"] == 1


def test_recorded_partial_run_is_credited_exactly(recorded):
    recorded.edit("pkg/mod.py", "return 2", "return 2 * 1")
    out = recorded.cli("run")  # recording is the default
    s = out["summary"]
    assert s["status"] == "passed" and s["ran"] == 2 and s["complete"] is True
    assert s["unrun_targets"] == [] and s["record_ok"] is True
    key = s["recorded"].pop("journal")
    assert s["recorded"] == {"mode": "coverage", "scope": "partial", "n_observed": 2}
    assert recorded.journal_files() == [f"{key}.sqlite"]  # appended, not yet rolled up
    assert [r[1] for r in recorded.runs()] == ["full", "partial"]

    sel = recorded.select()
    ev = sel["evidence"]
    assert sel["targets"] == []  # run 2 saw exactly this content
    assert ev["dirty_rule"]["unchanged_since_observation"] == ["pkg/mod.py"]
    assert ev["tests_refreshed_since_full"] == 2 and ev["contributing_runs"] == [1, 2]
    assert [t["runs"] for t in ev["trees"]] == [[1], [2]]
    assert recorded.tests()[T_A][1] == 1 and recorded.tests()[T_B][1] == 2


def test_second_edit_is_line_diffed_against_observed_content(recorded):
    recorded.edit("pkg/mod.py", "return 2", "return 2 * 1")
    recorded.cli("run", "--record")
    recorded.edit("pkg/mod.py", "return 1", "return 0 + 1")
    sel = recorded.select()
    # test_a: evidence from run 1 (commit), diff commit..now touches a and b
    # test_c: evidence from run 2 (dirty blob), diff blob..now touches a only
    # test_b: evidence from run 2, and b is unchanged since -> skipped
    assert sel["mode"] == "select" and sel["targets"] == [T_C, T_A]
    assert sel["evidence"]["dirty_rule"] == {"unchanged_since_observation": [], "forced_wholesale": []}


def test_commit_after_partial_run_diffs_from_evidence_not_head(recorded):
    recorded.edit("pkg/mod.py", "return 2", "return 2 * 1")
    recorded.cli("run", "--record")
    recorded.edit("pkg/mod.py", "return 1", "return 0 + 1")
    recorded.commit("edit a and b")
    sel = recorded.select()
    ev = sel["evidence"]
    assert sel["targets"] == [T_C, T_A]
    assert ev["commits_behind"] == 1 and ev["head"] != ev["evidence_commits"][0]
    # once the new state is recorded, nothing is left to run
    recorded.cli("run", "--record")
    assert recorded.select()["targets"] == []
    assert recorded.select()["evidence"]["trees"][-1]["commit"] == recorded.head()[:8]


def test_new_tests_are_targeted_as_whole_files(recorded):
    recorded.write("tests/test_new.py", "def test_new():\n    assert True\n")  # untracked
    recorded.write("tests/test_m.py", recorded.read("tests/test_m.py") + "\ndef test_d():\n    assert True\n")
    sel = recorded.select()
    assert sel["mode"] == "select"
    assert sel["selected_files"] == {
        "tests/test_m.py": "1 test(s) not in the map: test_d",
        "tests/test_new.py": "1 test(s) not in the map: test_new",
    }
    assert sel["targets"] == ["tests/test_m.py", "tests/test_new.py"]
    assert set(sel["selected"]) == {T_A, T_B, T_C}  # subsumed by the file target


def test_test_module_changes_never_escalate_to_run_all(recorded):
    recorded.edit("tests/test_m.py", "def test_b():\n    assert b() == 2\n\n", "")  # delete a test
    sel = recorded.select()
    assert sel["mode"] == "select"
    # test_b's node id no longer exists, so the file is the target, not the ids
    assert sel["targets"] == ["tests/test_m.py"]
    assert sel["selected_files"] == {"tests/test_m.py": "1 known test(s) not found statically: test_b"}
    assert set(sel["selected"]) == {T_A, T_B, T_C}
    assert all(r.startswith("test file changed") for r in sel["selected"].values())
    # editing one test's body selects that test: the tests that enter it
    recorded.git("checkout", "--", "tests/test_m.py")
    recorded.edit("tests/test_m.py", "assert a() == 1", "assert a() == 0 + 1")
    sel = recorded.select()
    assert sel["selected"] == {T_A: "touches changed function tests/test_m.py::test_a"}
    assert sel["targets"] == [T_A] and sel["selected_files"] == {}
    # a changed decorator can change which ids exist: the module runs
    recorded.edit("tests/test_m.py", "def test_a():", "@staticmethod\ndef test_a():")
    sel = recorded.select()
    assert set(sel["selected"]) == {T_A, T_B, T_C} and sel["targets"] == ["tests/test_m.py"]
    assert sel["selected"][T_A] == "test file changed: tests/test_m.py"


def test_import_time_change_in_production_code_runs_all(recorded):
    recorded.edit("pkg/mod.py", "def a():", "X = a\ndef a():")
    recorded.edit("pkg/mod.py", "X = a\n", "X = print('imported')\n")
    sel = recorded.select()
    assert sel["mode"] == "run_all"
    assert sel["reasons"] == ["module-level change in import-time file: pkg/mod.py"]
    assert sel["targets"] == ["tests/test_m.py"] and sel["selected"][T_A] == "run_all"
    assert sel["units"]["module_level"] == {"pkg/mod.py": [
        "new assignment to X (line 1): its value is not a plain expression"]}


def test_conftest_change_runs_all(recorded):
    recorded.write("tests/conftest.py", "import pytest\n")
    sel = recorded.select()
    assert sel["mode"] == "run_all" and sel["reasons"] == ["conftest changed: tests/conftest.py"]


def test_non_python_files_follow_the_tracked_untracked_policy(recorded):
    recorded.write("scratch.json", "{}")  # untracked, present at observation
    assert recorded.record().returncode == 0
    recorded.write("scratch.json", "{\"a\": 1}")  # changed since: still ignored
    sel = recorded.select()
    assert sel["mode"] == "select" and sel["targets"] == []
    assert "scratch.json" not in sel["evidence"]["dirty_rule"]["forced_wholesale"]
    con = recorded.db()
    assert con.execute("SELECT COUNT(*) FROM blobs").fetchone() == (0,)  # only .py content is kept
    recorded.write("pyproject.toml", recorded.read("pyproject.toml") + "# tracked change\n")
    sel = recorded.select()
    assert sel["mode"] == "run_all" and sel["reasons"] == ["non-Python file changed: pyproject.toml"]


def test_configured_inert_patterns_are_not_a_change(recorded):
    recorded.write("pyproject.toml", recorded.read("pyproject.toml")
                   + '\n[tool.prongs]\ninert = ["*.svg", "hashes.json", "assets/*"]\n')
    for path in ("pkg/logo.svg", "pkg/hashes.json", "assets/img/a.png", "pkg/data.json"):
        recorded.write(path, "x")
    recorded.commit()
    sel = recorded.select()
    assert sel["mode"] == "run_all" and sel["reasons"] == [
        "non-Python file changed: pkg/data.json", "non-Python file changed: pyproject.toml",
    ]


def test_configured_inert_patterns_never_hide_python(recorded):
    recorded.write("pyproject.toml", recorded.read("pyproject.toml")
                   + '\n[tool.prongs]\ninert = ["pkg/*"]\n')
    recorded.write("pkg/data.json", "x")
    recorded.edit("pkg/mod.py", "return 2", "return 2 * 1")
    recorded.commit()
    sel = recorded.select()
    assert sel["changed_functions"] == ["pkg/mod.py::b"]
    assert sel["reasons"] == ["non-Python file changed: pyproject.toml"]


def test_deleted_test_is_retired_by_the_next_full_run(recorded):
    recorded.edit("tests/test_m.py", "def test_b():\n    assert b() == 2\n\n", "")
    assert recorded.record().returncode == 0
    tests = recorded.tests()
    assert tests[T_B][2] == 2  # retired by run 2
    sel = recorded.select()
    assert sel["n_total"] == 2 and sel["targets"] == []
    assert sel["evidence"]["dirty_rule"]["unchanged_since_observation"] == ["tests/test_m.py"]


def test_deleted_module_is_excluded_from_selection(recorded):
    (recorded.path / "tests/test_m.py").unlink()
    sel = recorded.select()
    assert sel["n_total"] == 0 and sel["evidence"]["missing_modules"] == ["tests/test_m.py"]


def test_explicit_base_collapses_to_one_tree_and_warns_when_off_evidence(recorded):
    recorded.edit("pkg/mod.py", "return 2", "return 2 * 1")
    sel = recorded.select(base="HEAD")
    assert sel["targets"] == [T_C, T_B]
    assert sel["evidence"]["base_source"] == "explicit" and sel["evidence"]["warnings"] == []
    assert sel["evidence"]["trees"] == [{"commit": "HEAD", "dirty": [], "unknown": [], "runs": "all"}]
    recorded.commit("edit b")
    sel = recorded.select(base="HEAD~1")
    assert sel["targets"] == [T_C, T_B]
    assert sel["evidence"]["warnings"] == []  # HEAD~1 is the evidence commit
    sel = recorded.select(base="HEAD")
    assert sel["evidence"]["warnings"] and "not an evidence commit" in sel["evidence"]["warnings"][0]


def test_commit_to_commit_selection(recorded):
    """The replay harness diffs two commits with the map built at the first."""
    recorded.edit("pkg/mod.py", "return 1", "return 0 + 1")
    first = recorded.head()
    second = recorded.commit("edit a")
    sel = recorded.select(base=first, head=second)
    assert sel["targets"] == [T_C, T_A] and sel["changed_functions"] == ["pkg/mod.py::a"]


def test_no_record_leaves_the_journal_alone(recorded):
    recorded.edit("pkg/mod.py", "return 2", "return 2 * 1")
    out = recorded.cli("run", "--no-record")
    assert out["summary"]["ran"] == 2 and "recorded" not in out["summary"]
    assert [r[1] for r in recorded.runs()] == ["full"]


def test_targets_that_never_ran_are_reported(recorded):
    recorded.write(
        "tests/test_m.py",
        "import pytest\npytest.skip('whole module', allow_module_level=True)\n" + recorded.read("tests/test_m.py"),
    )
    out = recorded.cli("run", code=2)
    s = out["summary"]
    assert s["ran"] == 0 and s["failed"] == 0
    # the module is skipped at import, so pytest collects nothing: exit 5
    assert s["status"] == "error" and s["complete"] is False
    assert out["error"].startswith("pytest exit 5")
    assert out["collect_skipped"] == ["tests/test_m.py"]
    assert s["unrun_targets"] == ["tests/test_m.py"]
    assert out["conservation"]["conserved"] is False
    assert out["conservation"]["not_executed"] == sorted([T_A, T_B, T_C])
    assert s["record_ok"] is True  # the journal saw exactly what ran: nothing


def test_unknown_revision_is_a_clean_error(recorded):
    assert recorded.select(base="nope")["error"] == "unknown revision: nope"
    assert recorded.cli("affected", "--base", "nope", code=2)["error"] == "unknown revision: nope"


def test_non_git_directory_is_a_clean_error(tmp_path):
    from prongs.select import select

    assert select(tmp_path / "map.sqlite", tmp_path)["mode"] == "error"
    assert not (tmp_path / "map.sqlite").exists()  # nothing was created


def test_unittest_style_classes_are_found_statically(recorded):
    recorded.write(
        "tests/test_u.py",
        "import unittest\nfrom pkg.mod import a\n\nclass ModTests(unittest.TestCase):\n"
        "    def test_a(self):\n        self.assertEqual(a(), 1)\n",
    )
    recorded.commit("unittest style")
    assert recorded.record().returncode == 0
    recorded.edit("tests/test_u.py", "assertEqual(a(), 1)", "assertEqual(a(), 0 + 1)")
    sel = recorded.select()
    assert sel["selected"] == {
        "tests/test_u.py::ModTests::test_a":
            "touches changed function tests/test_u.py::ModTests.test_a"}
    assert sel["targets"] == ["tests/test_u.py"] and sel["selected_files"] == {}


def test_skip_receipt_is_tied_to_the_evidence(recorded):
    recorded.edit("pkg/mod.py", "return 2", "return 2 * 1")
    out = recorded.cli("affected")
    receipt = out["skip_receipt"]
    assert receipt["skipped"] == 1 and receipt["evidence"]["runs"] == [1]
    assert receipt["evidence"]["commits"] == [recorded.head()[:8]]
    assert receipt["evidence"]["last_full_run"] == 1 and receipt["warnings"] == []
    recorded.write("tests/conftest.py", "import pytest\n")
    assert recorded.cli("affected")["skip_receipt"]["skipped"] == 0


def test_cli_affected_reports_evidence(recorded):
    out = recorded.cli("affected")
    assert out["mode"] == "select" and out["targets"] == []
    assert out["evidence"]["last_full_run"]["id"] == 1 and out["evidence"]["commits_behind"] == 0
    assert "skip_receipt" in out


def test_targets_are_in_the_order_pytest_collects_the_tree(repo):
    # a directory's entries by name, file or directory alike, and a file's
    # ids where the file is: the selected tests meet each other as they do
    # in the suite. It also keeps a directory's targets together: pytest
    # collects a file target's directory afresh, and a target in tests/
    # between two in tests/sub/ would leave tests/sub/conftest.py's fixtures
    # bound to a directory node the second no longer hangs from ("fixture
    # 'thing' not found", from pytest 9)
    for sub, ids, whole in (("sub", "test_s", "test_w"), ("zub", "test_t", "test_v")):
        repo.write(f"tests/{sub}/conftest.py",
                   f"import pytest\n\n\n@pytest.fixture\ndef {sub}_thing():\n    return 1\n")
        repo.write(f"tests/{sub}/{ids}.py", f"from pkg.mod import a, b\n\n\ndef test_x({sub}_thing):\n"
                   f"    assert a() == {sub}_thing\n\n\ndef test_y():\n    assert b() == 2\n")
        repo.write(f"tests/{sub}/{whole}.py",
                   "from pkg.mod import a\n\n\ndef test_w():\n    assert a() == 1\n")
    repo.write("tests/test_top.py", "from pkg.mod import a\n\n\ndef test_top():\n    assert a() == 1\n")
    repo.commit("subdirectories with a conftest each, either side of tests/'s own files")
    assert repo.record().returncode == 0
    repo.edit("pkg/mod.py", "return 1", "return 0 + 1")
    assert repo.select()["targets"] == [
        "tests/sub/test_s.py::test_x", "tests/sub/test_w.py", T_C, T_A, "tests/test_top.py",
        "tests/zub/test_t.py::test_x", "tests/zub/test_v.py"]
    out = repo.cli("run", "--no-record")
    assert (out["summary"]["status"], out["summary"]["passed"], out["failures"]) == ("passed", 7, [])


def test_the_tests_of_another_suite_are_not_this_ones(repo):
    # a repository with two suites (unit tests here, integration tests in a
    # job of their own) and no testpaths: pytest is told which paths are
    # this suite, and so is prongs
    repo.write("pyproject.toml", "")
    repo.write("other/conftest.py", "import pytest\n\n\n@pytest.fixture\ndef browser():\n    return 1\n")
    repo.write("other/test_o.py", "def test_o(browser):\n    assert browser == 2\n")
    repo.write("conftest.py", "")
    repo.commit("another suite, which fails here")
    repo.env["PRONGS_SUITE"] = "tests"
    # no map yet: everything runs, and everything is tests/
    first = repo.cli("run")
    assert (first["summary"]["status"], first["summary"]["ran"]) == ("passed", 3)
    repo.write("other/test_o.py", "def test_o(browser):\n    assert browser == 3\n")
    repo.write("other/test_new.py", "def test_new():\n    assert False\n")
    repo.write("other/conftest.py", "import pytest\n\n\n@pytest.fixture\ndef browser():\n    return 3\n")
    repo.git("add", "-A")
    out = repo.cli("affected")
    assert (out["mode"], out["targets"], out["run_all_reasons"]) == ("select", [], [])
    assert out["units"]["outside"] == ["other/conftest.py", "other/test_new.py", "other/test_o.py"]
    # without the setting they are tests like any other, and the conftest
    # one that may reach every test
    del repo.env["PRONGS_SUITE"]
    out = repo.cli("affected")
    assert (out["mode"], out["run_all_reasons"]) == ("run_all", ["conftest changed: other/conftest.py"])
    # a conftest above the suite applies to it, setting or not
    repo.env["PRONGS_SUITE"] = "tests"
    repo.write("conftest.py", "import os\n")
    out = repo.cli("affected")
    assert (out["mode"], out["run_all_reasons"]) == ("run_all", ["conftest changed: conftest.py"])


def test_a_deleted_test_file_takes_its_evidence_with_it(repo):
    # main moves on: a test file is deleted, then a module-level line
    # changes. Each commit gets its full recorded run. A later change is
    # compared with the newest run's tree alone: the deleted file's tests
    # are no reason to keep diffing against the commit that last ran them
    repo.write("tests/test_old.py", "from pkg.mod import a\n\n\ndef test_old():\n    assert a() == 1\n")
    repo.commit("a test file that will go")
    assert repo.record().returncode == 0
    (repo.path / "tests/test_old.py").unlink()
    repo.commit("gone")
    assert repo.record().returncode == 0
    repo.edit("pkg/mod.py", "def a():", "LIMIT = 3\n\n\ndef a():")
    newest = repo.commit("a module-level line")
    assert repo.record().returncode == 0
    repo.edit("pkg/mod.py", "return 2", "return 2 * 1")
    sel = repo.select()
    assert [t["commit"] for t in sel["evidence"]["trees"]] == [newest[:8]]
    assert (sel["mode"], sel["targets"]) == ("select", [T_C, T_B])
