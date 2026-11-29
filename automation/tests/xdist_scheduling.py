"""How pytest-xdist splits the suite between workers: a class's tests together, anything else one by one.

xdist's default load distribution gives a class's tests to whichever worker is free, and every
worker that gets one runs the class's setUpClass again: the mutation harness's toy run (about a
minute of four parallel jobs) ran twice, at once. Its loadscope keeps classes whole but also puts all
of a module's functions on one worker, which serializes the run_lanes modules. Its loadgroup could
mark just the classes that need it, but it renames items through ``item._nodeid``, which pytest 9.2
no longer reads.

conftest.py imports the hook, so it takes effect when pytest loads that conftest before the
session starts: when the run names automation/tests, or names nothing and uses testpaths.
"""

from __future__ import annotations

from typing import Any

import pytest


def class_scope(nodeid: str) -> str:
    """The unit one worker runs: the test's class, or the test itself when it has none."""
    # The file path may hold '[' and a parameter id may hold '::'; neither is a class.
    path, _, rest = nodeid.partition("::")
    names = rest.split("[", 1)[0].split("::")
    return "::".join([path, *names[:-1]]) if len(names) > 1 else nodeid


def _class_scope_scheduling() -> type:
    from xdist.scheduler import LoadScopeScheduling

    class ClassScopeScheduling(LoadScopeScheduling):
        # _split_scope is how xdist's own LoadFileScheduling refines loadscope.
        def _split_scope(self, nodeid: str) -> str:
            return class_scope(nodeid)

        def remove_node(self, node: Any) -> str | None:
            # loadscope puts a crashed worker's unfinished unit back on the queue with the test it
            # crashed in, and hands it to an idle worker before the run stops, which crashes too
            # (seen on CI's Linux runners). Like xdist's load distribution, report it once.
            workload = self.assigned_work.get(node, {})
            crashed = next((nodeid for unit in workload.values() for nodeid, done in unit.items() if not done), None)
            for unit in workload.values():
                if crashed in unit:
                    unit[crashed] = True
            super().remove_node(node)
            return crashed

    return ClassScopeScheduling


def _uses_class_scope(config: pytest.Config) -> bool:
    """-n gives dist "load", as does --dist load; another --dist mode keeps xdist's meaning."""
    return config.pluginmanager.hasplugin("xdist") and config.getoption("dist") == "load"


@pytest.hookimpl(optionalhook=True)  # the suite also runs without xdist: Tools/mutate runs it in one process
def pytest_xdist_make_scheduler(config: pytest.Config, log: Any) -> Any:
    """pytest-xdist's hook: the class scheduler for ``-n`` (or ``--dist load``), xdist's own otherwise."""
    return _class_scope_scheduling()(config, log) if _uses_class_scope(config) else None


def pytest_configure(config: pytest.Config) -> None:
    """A crashed worker ends the run unless --max-worker-restart says otherwise.

    xdist's scope schedulers, this one among them, can wait forever for the worker that replaces a
    crashed one when the other workers finish first, and xdist's loadscope reruns the test that
    crashed on the replacement. The crash is reported once, as a failure of the test it happened in,
    and the run stops. Runs before xdist's own pytest_configure (trylast) reads the option.
    """
    if _uses_class_scope(config) and config.getoption("maxworkerrestart") is None:
        config.option.maxworkerrestart = "0"
