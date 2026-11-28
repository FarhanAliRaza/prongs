"""Reading what the forked copies of a probing run answered (probe.py). The
run itself is exercised through `prongs run` in tests/test_run.py."""

from __future__ import annotations

import json

from prongs import probe

V, W = "tests/test_p.py::test_v", "tests/test_p.py::test_w"


def answers(tmp_path, *copies: tuple[int, str, list[str], list[str]]):
    for index, after, ran, failed in copies:
        (tmp_path / f"{index}.json").write_text(json.dumps(
            {"after": after, "ran": ran, "failed": failed}))
    (tmp_path / "7.tmp").write_text("{")  # a copy killed while it wrote
    return probe.fails_after(tmp_path, [V, W])


def test_the_first_test_a_copy_failed_after_is_the_answer(tmp_path):
    assert answers(
        tmp_path,
        (0, "t::a", [V, W], [W]),      # the very first test: nothing ran before it
        (1, "t::b", [V], []),
        (2, "t::c", [V], [V]),
        (3, "t::d", [], []),
    ) == {V: "t::c", W: "t::a"}


def test_a_failure_first_seen_once_collection_was_over_names_nothing(tmp_path):
    # no copy made while the modules were collected failed it, and the one
    # made before the first test did: which module it was is not known
    assert answers(
        tmp_path,
        (0, "tests/test_a.py", [V, W], []),
        (1, "", [V, W], [V]),
        (2, "t::a", [W], [W]),
    ) == {V: None, W: "t::a"}


def test_no_answer_without_the_copy_before_the_first_failure(tmp_path):
    # the copy after t::b hung and was killed: the test may have been failing
    # since then, so t::c is not named. A test no copy failed has no answer
    assert answers(
        tmp_path,
        (0, "t::a", [V, W], []),
        (2, "t::c", [V, W], [V]),
    ) == {V: None, W: None}
