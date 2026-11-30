"""Make every test's process ancestry deterministic under pytest, and keep a class's tests together under xdist.

The ``ps`` double lives in ``fake_ps`` so the synced test modules that run ``run_agent.sh``
can import it themselves under ``unittest``. Importing it here covers the whole pytest session.
"""

import os
import tempfile

import automation.tests.fake_ps  # noqa: F401
from automation.tests.xdist_scheduling import pytest_configure, pytest_xdist_make_scheduler  # noqa: F401

# The supervisor's run lock lives under XDG_STATE_HOME (SPEC-008); keep the suite's out of $HOME.
# Each xdist worker imports this file in its own process, so each gets a directory of its own.
os.environ["XDG_STATE_HOME"] = tempfile.mkdtemp(prefix="boundroom-test-state-")

# A git commit otherwise starts a detached `git maintenance run --auto`, which takes
# .git/objects/maintenance.lock for a moment and fails the tests that check a command wrote nothing.
# GIT_CONFIG_COUNT reaches every git a test starts with the inherited environment, and wins over
# GIT_CONFIG_GLOBAL=/dev/null and every configuration file.
QUIET_GIT = (("maintenance.auto", "false"), ("gc.auto", "0"))
_count = int(os.environ.get("GIT_CONFIG_COUNT") or 0)
for _offset, (_key, _value) in enumerate(QUIET_GIT):
    os.environ[f"GIT_CONFIG_KEY_{_count + _offset}"] = _key
    os.environ[f"GIT_CONFIG_VALUE_{_count + _offset}"] = _value
os.environ["GIT_CONFIG_COUNT"] = str(_count + len(QUIET_GIT))
