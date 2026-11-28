"""What an order-dependent test fails after, found in one run.

An order-dependent test fails after other tests and passes without them:
something they leave behind in the process trips it up. To find what, the
tests that ran before it are run once more, in the same order, in one
process, and that process is forked at every step: the copy holds exactly
what has happened so far, tries the order-dependent test (the victim) and
exits with the answer. The first step after which a copy's victim fails,
where it failed in the run (the same line raising), is the one. The original never runs the victim, so
it stays as the steps left it, and the copies run beside it on other cores:
the search costs about one run of those tests, not one per guess.

A step is one of two things, and both leave things behind:

  a test module collected   importing it runs its module-level code. The
                            copy made here starts a pytest session of its
                            own for the victim: the outer one has collected
                            nothing the victim needs yet
  a test run                the copy runs the victim's own item, in the
                            session as it stands (its fixtures and all)

This module is the pytest side. The run that looks sets PRONGS_PROBE to
{"victims": {node id: where its failure was raised}, "args": extra pytest
arguments, "out": directory}; each copy writes <out>/<index>.json:
{"after": the module or test of its step, "ran": the victims it has an
answer for, "failed": those that failed that way}. `fails_after` reads them.

Only where a process can be forked (not on Windows). A copy that hangs (a
lock another thread held when it was made) is killed, and a victim that
fails some other way in a copy has no answer there: the search then says
nothing rather than guess.
"""

from __future__ import annotations

import json
import os
import signal
import time
import warnings
from pathlib import Path

import pytest

ENV = "PRONGS_PROBE"
PATIENCE = 120.0  # seconds a copy may take over the victims
UNKNOWN = ""      # the step of a copy made once collection was over: all of it


def available() -> bool:
    return hasattr(os, "fork")


def fails_after(out: Path, victims: list[str]) -> dict[str, str | None]:
    """For each victim, the step (a test id, or a module's path) after which
    a copy first failed it, when the copy before that one passed it (or it
    was the first): else None."""
    answers: dict[int, dict] = {}
    for path in Path(out).glob("*.json"):
        try:
            answers[int(path.stem)] = json.loads(path.read_text())
        except ValueError:
            continue
    found: dict[str, str | None] = {}
    for victim in victims:
        first = min((i for i, a in answers.items() if victim in a["failed"]), default=None)
        before = answers.get(first - 1) if first else None
        clean = first == 0 or (before is not None and victim in before["ran"])
        found[victim] = (answers[first]["after"] or None) if first is not None and clean else None
    return found


class Probe:
    """Collects and runs the tests but the victims; after each module is
    collected and after each test, a forked copy tries the victims that have
    not failed yet (and, among tests, that come later in the collection)."""

    def __init__(self, victims: dict[str, str], args: list[str], out: str):
        self.out = Path(out)
        self.errors = victims
        self.args = args
        self.pending = set(victims)
        self.items: dict[str, pytest.Item] = {}
        self.modules: set[str] = set()      # collected so far
        self.position: dict[str, int] = {}  # victim -> tests that run before it
        self.index = 0                      # of the next copy
        self.ran = 0                        # tests the session has run
        self.copies: dict[int, tuple[int, float]] = {}  # pid -> (index, started)
        self.jobs = max(1, (os.cpu_count() or 2) - 1)

    @pytest.hookimpl(wrapper=True)
    def pytest_make_collect_report(self, collector):
        # collecting a module is importing it. pytest does that for one
        # module after the other, before it reports any test
        report = yield
        if isinstance(collector, pytest.Module) and collector.nodeid not in self.modules:
            self.modules.add(collector.nodeid)
            self.fork(collector.nodeid, sorted(self.pending), self.fresh)
        return report

    @pytest.hookimpl(trylast=True)
    def pytest_collection_modifyitems(self, session, config, items):
        others = []
        for item in items:
            if item.nodeid in self.errors:
                self.items[item.nodeid] = item
                self.position[item.nodeid] = len(others)
            else:
                others.append(item)
        self.pending &= set(self.items)
        last = max((self.position[v] for v in self.pending), default=0)
        items[:] = others[:last]  # nothing after the last victim ran before any of them
        # the session as it starts on its tests: what the copies made during
        # collection said, seen through the victims' own items
        self.fork(UNKNOWN, sorted(self.pending), lambda victims: self.attempt(session, victims))

    @pytest.hookimpl(wrapper=True)
    def pytest_runtest_protocol(self, item, nextitem):
        result = yield
        self.ran += 1
        victims = sorted(v for v in self.pending if self.position[v] >= self.ran)
        if victims:
            self.fork(item.nodeid, victims, lambda victims: self.attempt(item.session, victims))
        elif not self.pending:
            item.session.shouldstop = "every order-dependent test has its answer"
        return result

    def fork(self, after: str, victims: list[str], attempt) -> None:
        index, self.index = self.index, self.index + 1
        self.collect(wait=len(self.copies) >= self.jobs)
        victims = [v for v in victims if v in self.pending]
        if not victims:
            return
        with warnings.catch_warnings():
            warnings.simplefilter("ignore")  # 3.12+: forking with threads alive is deprecated
            pid = os.fork()
        if pid:
            self.copies[pid] = (index, time.monotonic())
            return
        code = 1
        try:
            results = attempt(victims)
            failed = [v for v in victims if v in results and results[v]["status"] == "failed"]
            same = [v for v in failed if results[v].get("crash_at") == self.errors[v]]
            answer = {
                "after": after,
                # failing somewhere else is no answer: neither clean nor this failure
                "ran": [v for v in victims if v in results and (v not in failed or v in same)],
                "failed": same,
            }
            tmp = self.out / f"{index}.tmp"
            tmp.write_text(json.dumps(answer))
            tmp.rename(self.out / f"{index}.json")
            code = 0
        finally:
            os._exit(code)  # never back into the session this is a copy of

    def fresh(self, victims: list[str]) -> dict[str, dict]:
        """The victims in a pytest session of this copy's own."""
        from prongs.daemon import ResultCollector

        os.environ.pop(ENV, None)
        collector = ResultCollector()
        functions = list(dict.fromkeys(v.split("[", 1)[0] for v in victims))
        pytest.main([*self.args, *functions, "-q", "--no-header", "-p", "no:cacheprovider"],
                    plugins=[collector])
        return {r["id"]: r for r in collector.results}

    def attempt(self, session, victims: list[str]) -> dict[str, dict]:
        """The victims' own items, in the session as it stands."""
        from _pytest.runner import runtestprotocol

        from prongs.daemon import ResultCollector

        collector = ResultCollector()
        for n, victim in enumerate(victims):
            item = self.items[victim]
            following = self.items[victims[n + 1]] if n + 1 < len(victims) else None
            try:
                # what pytest does between two tests: leave the scopes the
                # next one is not in
                session._setupstate.teardown_exact(item)
            except Exception:
                pass
            for report in runtestprotocol(item, nextitem=following, log=False):
                collector.pytest_runtest_logreport(report)
        return {r["id"]: r for r in collector.results}

    def collect(self, wait: bool = False, everything: bool = False) -> None:
        """Take in the copies that are done; with `wait`, until one is (and
        with `everything`, all of them). A copy out of patience is killed."""
        while self.copies:
            done = False
            for pid, (index, started) in list(self.copies.items()):
                finished, _ = os.waitpid(pid, os.WNOHANG)
                if not finished and time.monotonic() - started > PATIENCE:
                    os.kill(pid, signal.SIGKILL)
                    finished, _ = os.waitpid(pid, 0)
                if finished:
                    del self.copies[pid]
                    done = True
                    self.answered(index)
            if not (everything or (wait and not done)):
                return
            if self.copies:
                time.sleep(0.01)

    def answered(self, index: int) -> None:
        try:
            answer = json.loads((self.out / f"{index}.json").read_text())
        except (OSError, ValueError):
            return
        self.pending -= set(answer["failed"])  # each has its first failure: no more copies for it

    def pytest_sessionfinish(self, session):
        self.collect(everything=True)


def register(config) -> None:
    spec = os.environ.get(ENV)
    if spec and available() and not config.pluginmanager.has_plugin("prongs-probe"):
        spec = json.loads(spec)
        config.pluginmanager.register(
            Probe(spec["victims"], spec["args"], spec["out"]), "prongs-probe")
