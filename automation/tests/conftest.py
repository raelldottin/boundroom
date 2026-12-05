"""Make every test's process ancestry deterministic under pytest, and keep a class's tests together under xdist.

The ``ps`` double lives in ``fake_ps`` so the synced test modules that run ``run_agent.sh``
can import it themselves under ``unittest``. Importing it here covers the whole pytest session.
"""

import os
import tempfile

import automation.tests.fake_ps  # noqa: F401
from automation.tests import quiet_git
from automation.tests.xdist_scheduling import pytest_configure, pytest_xdist_make_scheduler  # noqa: F401

# The supervisor's run lock lives under XDG_STATE_HOME (SPEC-008); keep the suite's out of $HOME.
# Each xdist worker imports this file in its own process, so each gets a directory of its own.
os.environ["XDG_STATE_HOME"] = tempfile.mkdtemp(prefix="boundroom-test-state-")

# See quiet_git: no setting a caller injected reaches the suite's git, and no background
# maintenance holds a lock in a .git a test snapshots.
quiet_git.isolate(os.environ)
