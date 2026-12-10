"""End what a real-process test started, whether it passed, failed or was interrupted.

A test that runs a runner which loops until it is stopped must not leave that loop behind when
the code under test fails to stop it. ``kill_processes_naming`` kills every process whose command
line holds one of the given marks, such as the test's own ``tmp_path``, with its process group
unless that group is the test process's own. Nothing else is touched.
"""

from __future__ import annotations

import os
import signal
import time
from pathlib import Path

from automation.supervisor import quiet_wait


def kill_processes_naming(*marks: Path) -> list[int]:
    """Kill every process whose command line names one of *marks*; returns the pids it found."""
    texts = {text for mark in marks for text in (str(mark), str(mark.resolve()))}
    found: list[int] = []
    for _ in range(5):
        rows = quiet_wait.read_processes() or []
        ours = [proc for proc in rows if proc.pid != os.getpid() and any(text in proc.command for text in texts)]
        if not ours:
            break
        for proc in ours:
            found.append(proc.pid)
            try:
                if proc.pgid > 0 and proc.pgid != os.getpgrp():
                    os.killpg(proc.pgid, signal.SIGKILL)
                else:
                    os.kill(proc.pid, signal.SIGKILL)
            except (ProcessLookupError, PermissionError):
                pass
        time.sleep(0.2)
    return found
