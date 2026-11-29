"""The recorder as a pytest plugin: scope classification and provenance,
observed through the journal it writes."""

from __future__ import annotations

import json

from conftest import T_A, T_B, T_C


def test_full_run_records_scope_commit_and_counts(recorded):
    (rid, scope, commit, dirty, changed, n_collected, n_observed), = recorded.runs()
    assert (rid, scope, commit, dirty, changed, n_collected, n_observed) == (
        1, "full", recorded.head(), "{}", 0, 3, 3
    )
    assert {t: v[1] for t, v in recorded.tests().items()} == {
        "__collection__": 1, T_A: 1, T_B: 1, T_C: 1
    }


def test_node_id_run_is_partial(recorded):
    assert recorded.record(T_A).returncode == 0
    assert recorded.runs()[-1][1:] == ("partial", recorded.head(), "{}", 0, 1, 1)
    assert all(v[2] is None for v in recorded.tests().values())  # nothing retired


def test_subdirectory_and_keyword_runs_are_partial(recorded):
    recorded.write("tests/unit/__init__.py", "")
    recorded.write("tests/unit/test_u.py", "def test_u():\n    assert True\n")
    recorded.commit("unit dir")
    assert recorded.record().returncode == 0  # full: covers testpaths
    assert recorded.record("tests/unit").returncode == 0
    assert recorded.record("-k", "test_a").returncode == 0
    assert [r[1] for r in recorded.runs()] == ["full", "full", "partial", "partial"]


def test_collect_only_run_records_collection_without_retiring(recorded):
    assert recorded.record("--collect-only").returncode == 0
    assert recorded.runs()[-1][1] == "collect" and recorded.runs()[-1][6] == 0
    assert all(v[2] is None for v in recorded.tests().values())


def test_interrupted_full_run_is_downgraded_to_partial(recorded):
    recorded.write("tests/test_0_first.py", "def test_boom():\n    assert False\n")
    p = recorded.record("-x")
    assert p.returncode == 1
    assert recorded.runs()[-1][1] == "partial"
    assert recorded.tests()[T_A][2] is None  # test_m never ran; not retired


def test_empty_session_is_never_a_full_run(recorded):
    (recorded.path / "tests/test_m.py").unlink()
    assert recorded.record().returncode == 5  # no tests collected
    assert recorded.runs()[-1][1] == "partial"
    assert all(v[2] is None for v in recorded.tests().values())


def test_dirty_files_are_snapshotted_with_content(recorded):
    recorded.edit("pkg/mod.py", "return 2", "return 2 * 1")
    recorded.write("tests/test_extra.py", "def test_x():\n    assert True\n")  # untracked
    assert recorded.record().returncode == 0
    run = recorded.runs()[-1]
    dirty = json.loads(run[3])
    assert set(dirty) == {"pkg/mod.py", "tests/test_extra.py"}
    assert all(start == end for start, end in dirty.values())
    con = recorded.db()
    blobs = dict(con.execute("SELECT hash, content FROM blobs"))
    assert blobs[dirty["pkg/mod.py"][0]] == recorded.read("pkg/mod.py").encode()
    assert run[4] == 0  # tree did not change during the run


def test_file_written_during_the_run_is_flagged(recorded):
    recorded.write(
        "tests/test_writer.py",
        "import pathlib\n\ndef test_w():\n    pathlib.Path('pkg/generated.py').write_text('X = 1\\n')\n",
    )
    recorded.commit("writer test")
    assert recorded.record().returncode == 0
    run = recorded.runs()[-1]
    assert run[4] == 1
    assert json.loads(run[3])["pkg/generated.py"][0] is None  # absent at start, present at end
    sel = recorded.select()
    assert "changed while it ran" in " ".join(sel["evidence"]["warnings"])


def test_code_run_at_start_up_is_import_time_evidence(repo):
    # a conftest that sets the app up in pytest_configure (DRF does; pytest-
    # django does it even earlier) runs before plugins configure: the recorder
    # must already be listening, or a settings change escapes the run-all rule
    repo.write("pkg/settings.py", "DEFAULTS = {'x': 1}\n")
    repo.write("tests/conftest.py", "def pytest_configure(config):\n    import pkg.settings\n")
    repo.write("tests/test_s.py", "from pkg.settings import DEFAULTS\n\ndef test_x():\n    assert DEFAULTS['x'] == 1\n")
    repo.commit("settings read at start-up")
    assert repo.record().returncode == 0
    repo.edit("pkg/settings.py", "'x': 1", "'x': 2")
    sel = repo.select()
    assert sel["mode"] == "run_all"
    assert sel["reasons"] == ["module-level change in import-time file: pkg/settings.py"]


def test_a_run_of_the_whole_suite_is_a_full_run(repo):
    # no testpaths, two suites: the paths the `suite` setting names are all
    # there is to this map, so a run that covers them is a full run, and the
    # next one replaces its evidence instead of piling a tree on top
    repo.write("pyproject.toml", '[tool.prongs]\nsuite = ["tests"]\n')
    repo.write("other/test_o.py", "def test_o():\n    assert False\n")
    repo.commit("another suite")
    assert repo.record("tests").returncode == 0
    assert repo.record("tests/test_m.py").returncode == 0
    assert repo.record().returncode == 1  # more than the suite, with other/'s failure
    assert [r[1] for r in repo.runs()] == ["full", "partial", "full"]
