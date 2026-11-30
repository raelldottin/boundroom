"""Under xdist a class's tests share one worker and its setUpClass fixture is built once (xdist_scheduling.py)."""

from __future__ import annotations

import os
import subprocess
import sys
import textwrap
from pathlib import Path

import pytest

from automation.tests.xdist_scheduling import class_scope

REPO_ROOT = Path(__file__).resolve().parents[2]

RECORD = """
import os
from pathlib import Path


def record(event):
    with Path(os.environ["EVENT_LOG"]).open("a") as log:
        log.write(event + "\\n")
"""

CLASSES = RECORD + textwrap.dedent(
    """
    import unittest


    class Shared(unittest.TestCase):
        @classmethod
        def setUpClass(cls):
            record("setUpClass")


    class Inherits(Shared):
        pass


    class Plain(unittest.TestCase):
        pass


    for n in range(12):
        for case in (Shared, Inherits, Plain):
            setattr(case, f"test_{n}", lambda self: None)
    del case  # or pytest collects it as a fourth class
    """
)

FUNCTIONS = RECORD + "".join(
    f"\n\ndef test_function_{n}():\n    record('function ' + os.environ.get('PYTEST_XDIST_WORKER', 'main'))\n" for n in range(8)
)

# The other worker finishes the quick tests while a replacement for the crashed one starts: the
# race in which xdist's scope schedulers wait for that replacement forever.
CRASH = (
    RECORD
    + textwrap.dedent(
        """

        def test_crashes_its_worker():
            record("crash")
            os._exit(1)
        """
    )
    + "".join(f"\n\ndef test_quick_{n}():\n    pass\n" for n in range(4))
)


def run_project(tmp_path: Path, *args: str) -> tuple[subprocess.CompletedProcess[str], list[str]]:
    """A pytest run over a project of the files above, and the events its tests recorded."""
    for name, text in (("test_classes.py", CLASSES), ("test_functions.py", FUNCTIONS), ("test_crash.py", CRASH)):
        (tmp_path / name).write_text(text, encoding="utf-8")
    (tmp_path / "conftest.py").write_text(
        "from automation.tests.xdist_scheduling import pytest_configure, pytest_xdist_make_scheduler  # noqa: F401\n",
        encoding="utf-8",
    )
    log = tmp_path / "events.log"
    log.touch()
    # Not the outer run's PYTEST_ADDOPTS or xdist worker variables.
    env = {name: value for name, value in os.environ.items() if not name.startswith("PYTEST_")}
    env.update(EVENT_LOG=str(log), PYTHONPATH=str(REPO_ROOT))
    command = [sys.executable, "-m", "pytest", "-q", "-p", "no:cacheprovider", "-p", "no:logfire", *args]
    result = subprocess.run(command, cwd=tmp_path, env=env, capture_output=True, text=True, timeout=120, check=False)
    return result, log.read_text(encoding="utf-8").splitlines()


def passed(result: subprocess.CompletedProcess[str], count: int) -> bool:
    return result.returncode == 0 and f"{count} passed" in result.stdout


def function_workers(events: list[str]) -> set[str]:
    return {event.split()[1] for event in events if event.startswith("function ")}


def test_a_class_with_a_setupclass_builds_its_fixture_once_across_workers(tmp_path):
    result, events = run_project(tmp_path, "-n", "2", "test_classes.py")
    assert passed(result, 36), result.stdout + result.stderr
    # Shared, and Inherits through the setUpClass it inherits: once each, not once per worker.
    assert events == ["setUpClass", "setUpClass"]


def test_a_modules_functions_spread_over_the_workers(tmp_path):
    result, events = run_project(tmp_path, "-n", "2", "test_functions.py")
    assert passed(result, 8), result.stdout + result.stderr
    assert function_workers(events) == {"gw0", "gw1"}


def test_an_explicit_dist_mode_keeps_its_xdist_meaning(tmp_path):
    result, events = run_project(tmp_path, "-n", "2", "--dist", "loadfile", "test_functions.py")
    assert passed(result, 8), result.stdout + result.stderr
    assert len(function_workers(events)) == 1  # loadfile: the whole file on one worker


def test_a_test_that_crashes_its_worker_fails_once_and_ends_the_run(tmp_path):
    # run_project's timeout fails this test if the run waits for a replacement worker.
    result, events = run_project(tmp_path, "-n", "2", "-rf", "test_crash.py")
    output = result.stdout + result.stderr
    assert result.returncode == 1, output
    assert "crashed while running 'test_crash.py::test_crashes_its_worker'" in output, output
    # One failure report: a summary line per crash. The terminal width decides how much of it shows.
    reports = [line for line in result.stdout.splitlines() if line.startswith("FAILED test_crash.py::test_crashes_its_worker")]
    assert len(reports) == 1, output
    assert "1 failed" in result.stdout, output
    assert events == ["crash"]  # not run again on another worker


def test_without_xdist_the_hook_is_not_an_error(tmp_path):
    # Tools/mutate runs the suite in one process; a checkout without pytest-xdist does too.
    result, events = run_project(tmp_path, "-p", "no:xdist", "test_classes.py", "test_functions.py")
    assert passed(result, 44), result.stdout + result.stderr
    assert function_workers(events) == {"main"}


@pytest.mark.parametrize(
    ("nodeid", "scope"),
    [
        ("automation/tests/test_a.py::Shared::test_0", "automation/tests/test_a.py::Shared"),
        ("automation/tests/test_a.py::Outer::Inner::test_0", "automation/tests/test_a.py::Outer::Inner"),
        ("automation/tests/test_a.py::Shared::test_0[x::y]", "automation/tests/test_a.py::Shared"),
        ("tests[v2]/test_a.py::Shared::test_0[p]", "tests[v2]/test_a.py::Shared"),
        # A module's functions spread across workers, one test at a time.
        ("automation/tests/test_a.py::test_0", "automation/tests/test_a.py::test_0"),
        ("automation/tests/test_a.py::test_0[x::y]", "automation/tests/test_a.py::test_0[x::y]"),
        ("tests[v2]/test_a.py::test_0[p]", "tests[v2]/test_a.py::test_0[p]"),
    ],
)
def test_a_class_is_one_unit_and_a_function_is_its_own(nodeid, scope):
    assert class_scope(nodeid) == scope
