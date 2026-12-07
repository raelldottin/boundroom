"""Stop a runner session that is only waiting for the machine to quiet down (``--quiet-wait-limit``).

A runner on a loaded machine sometimes stops working and polls instead: ``sleep`` in a loop, or a
read of the load average, until the machine is less busy. Nothing it waits for is part of the
slice, and the session spends its budget and the slice's timeout doing nothing. With a limit set,
``run_next`` watches the runner's process tree and stops the session when, for that many seconds
without a break, the tree has a leaf process that is such a wait and the tree uses almost no CPU.
The session is then started once more, with ``RESTART_NOTE`` added to its prompt. If the second
session waits too, the slice fails with ``runner_waited_for_quiet_machine``.

What counts as waiting is deliberately narrow, so honest work is never stopped:

- a *leaf* of the runner's tree (a process with no child of its own) runs ``sleep``, or reads the
  load average (``uptime``, ``vm.loadavg``, ``/proc/loadavg``, ``getloadavg``);
- the whole tree, the runner included, used less than ``BUSY_SHARE`` of one core since the last look.

A runner thinking (no child at all), running tests (a busy leaf) or waiting on a model call with
an idle helper beside it (no waiting leaf) is never counted. Every look reads the process list
once: from ``/proc`` on Linux, from ``ps`` elsewhere. When it can't be read, that look counts as
not waiting. A span is judged only once it is long enough to measure ``BUSY_SHARE`` of a core at
the list's CPU resolution.
"""

from __future__ import annotations

import os
import re
import shlex
import shutil
import signal
import subprocess
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Callable, Mapping, Optional

# The tree may use this share of one core and still count as waiting: polling the load costs a little.
BUSY_SHARE = 0.05
# Two looks closer than this are too close to compare CPU, which is counted in steps of 10 ms or more.
MIN_SAMPLE_SECONDS = 2.0
# How long a stopped session gets to exit after SIGTERM before its process group is killed.
STOP_GRACE_SECONDS = 5.0
LOAD_PROBES = ("uptime", "loadavg", "getloadavg")
WAIT_PROGRAMS = frozenset({"sleep"})

RESTART_NOTE = (
    "## The supervisor restarted this session\n\n"
    "The supervisor stopped this slice's previous session because it was only waiting for the machine to "
    "become less busy. Don't wait for the machine, and don't poll the load average or sleep until it drops. "
    "Run each validation now, with less parallelism if its tool allows it, and if one fails or can't be run "
    "honestly, say so in the handoff. If this session only waits too, the slice fails."
)


@dataclass(frozen=True)
class Proc:
    """One row of ``ps``: a process, its parent, the CPU seconds it has used, and its command line."""

    pid: int
    ppid: int
    cpu_seconds: float
    command: str


@dataclass(frozen=True)
class TreeSample:
    """One look at the runner's tree: whether a leaf is a wait, and the CPU seconds the tree has used."""

    waiting_leaf: bool
    cpu_seconds: float


class RunnerWaiting(Exception):
    """The session was stopped: it only waited for *waited_seconds*, *elapsed_seconds* after it started."""

    def __init__(self, waited_seconds: float, elapsed_seconds: float) -> None:
        super().__init__(
            f"The runner's session only waited for the machine to quiet down for {waited_seconds:.0f} seconds, "
            "so the supervisor stopped it."
        )
        self.waited_seconds = waited_seconds
        self.elapsed_seconds = elapsed_seconds


class RunnerWaitedAgain(Exception):
    """The restarted session only waited too."""


_CPU = re.compile(r"^(?:(\d+)-)?(?:(\d+):)?(\d+):(\d+(?:\.\d+)?)$")


def cpu_seconds(text: str) -> float:
    """``ps``'s ``time`` column in seconds: ``m:ss.cc`` on macOS, ``[dd-]hh:mm:ss`` with procps."""
    match = _CPU.match(text.strip())
    if match is None:
        raise ValueError(f"not a CPU time: {text!r}")
    days, hours, minutes, seconds = match.groups()
    return int(days or 0) * 86400 + int(hours or 0) * 3600 + int(minutes) * 60 + float(seconds)


def parse_ps(text: str) -> list[Proc]:
    """Rows of ``ps -A -o pid=,ppid=,time=,command=``; a row that doesn't read is skipped."""
    rows: list[Proc] = []
    for line in text.splitlines():
        parts = line.split(None, 3)
        if len(parts) < 3:
            continue
        try:
            rows.append(Proc(int(parts[0]), int(parts[1]), cpu_seconds(parts[2]), parts[3] if len(parts) > 3 else ""))
        except ValueError:
            continue
    return rows


# The system's own ps, whatever PATH says: the process list is a fact the supervisor reads, and the
# test suite puts a ps double first on PATH (automation/tests/fake_ps.py).
SYSTEM_PATH = "/bin:/usr/bin"
PROC = Path("/proc")


def _ticks_per_second() -> int:
    try:
        return int(os.sysconf("SC_CLK_TCK"))
    except (AttributeError, ValueError, OSError):
        return 100


def read_proc(root: Path = PROC, *, ticks_per_second: Optional[int] = None) -> Optional[list[Proc]]:
    """Every process under a Linux ``/proc``, CPU in clock ticks, or ``None`` when *root* can't be listed.

    procps ``ps`` shows CPU time in whole seconds, too coarse to tell a busy second from an idle
    one, so on Linux the supervisor reads ``/proc/<pid>/stat`` itself. A process that exits between
    the listing and its read is skipped. With no command line (a kernel thread or a zombie), the
    command is ``(comm)``, as macOS ``ps`` shows a process that is starting or ending.
    """
    ticks = ticks_per_second or _ticks_per_second()
    try:
        names = os.listdir(root)
    except OSError:
        return None
    rows: list[Proc] = []
    for name in names:
        if not name.isdigit():
            continue
        try:
            stat = (root / name / "stat").read_text(errors="replace")
            cmdline = (root / name / "cmdline").read_bytes()
        except OSError:
            continue
        opened, closed = stat.find("("), stat.rfind(")")
        fields = stat[closed + 1 :].split()
        try:
            ppid, utime, stime = int(fields[1]), int(fields[11]), int(fields[12])
        except (IndexError, ValueError):
            continue
        command = cmdline.replace(b"\0", b" ").decode(errors="replace").strip()
        rows.append(Proc(int(name), ppid, (utime + stime) / ticks, command or f"({stat[opened + 1 : closed]})"))
    return rows


# How finely the process listing counts CPU: clock ticks from /proc, centiseconds from macOS ps,
# and whole seconds from procps or another ps.
if (PROC / "self" / "stat").exists():
    CPU_RESOLUTION_SECONDS = 1.0 / _ticks_per_second()
elif os.uname().sysname == "Darwin":
    CPU_RESOLUTION_SECONDS = 0.01
else:
    CPU_RESOLUTION_SECONDS = 1.0


def read_processes() -> Optional[list[Proc]]:
    """Every process on the machine, from ``/proc`` where it exists and from ``ps`` otherwise.

    ``None`` when neither can be read.
    """
    if (PROC / "self" / "stat").exists():
        return read_proc()
    ps = shutil.which("ps", path=SYSTEM_PATH)
    if ps is None:
        return None
    try:
        completed = subprocess.run(
            [ps, "-A", "-o", "pid=,ppid=,time=,command="],
            capture_output=True,
            text=True,
            errors="replace",
            timeout=10,
            env={**os.environ, "LC_ALL": "C"},
        )
    except (OSError, subprocess.SubprocessError):
        return None
    return parse_ps(completed.stdout) if completed.returncode == 0 else None


def is_wait(command: str) -> bool:
    """Whether a leaf's command line is a wait: it reads the load average, or runs ``sleep``.

    ``sleep`` may be any word of the line, so a shell loop such as ``while uptime; do sleep 30; done``
    still counts in the moment between two of its ``sleep`` children. macOS shows a process that
    is starting or ending as ``(sleep)``.
    """
    if any(probe in command for probe in LOAD_PROBES):
        return True
    stripped = command.strip()
    if stripped.startswith("(") and stripped.endswith(")"):
        stripped = stripped[1:-1]
    try:
        words = shlex.split(stripped)
    except ValueError:
        words = stripped.split()
    return any(Path(word.strip(";&|()")).name in WAIT_PROGRAMS for word in words)


def sample_tree(processes: list[Proc], root: int) -> Optional[TreeSample]:
    """The runner's tree under *root*, or ``None`` when *root* isn't listed or has no child."""
    children: dict[int, list[Proc]] = {}
    by_pid: dict[int, Proc] = {}
    for proc in processes:
        children.setdefault(proc.ppid, []).append(proc)
        by_pid[proc.pid] = proc
    if root not in by_pid or not children.get(root):
        return None
    tree = [by_pid[root]]
    leaves: list[Proc] = []
    pending = list(children[root])
    while pending:
        proc = pending.pop()
        tree.append(proc)
        below = children.get(proc.pid, [])
        if below:
            pending.extend(below)
        else:
            leaves.append(proc)
    return TreeSample(
        waiting_leaf=any(is_wait(leaf.command) for leaf in leaves),
        cpu_seconds=sum(proc.cpu_seconds for proc in tree),
    )


class Watch:
    """How long a runner's tree has only waited, from one look to the next.

    The CPU check runs twice: between two looks at least ``MIN_SAMPLE_SECONDS`` apart, and over the
    whole span once it reaches the limit, so a burst of work ends the span while the CPU
    clock's resolution between close looks doesn't.

    A span is judged only once it is long enough for ``BUSY_SHARE`` of a core to show at the
    listing's CPU resolution (*resolution_seconds*), so a coarse clock can't make work look idle.
    """

    def __init__(self, limit_seconds: float, resolution_seconds: float = 0.01) -> None:
        self.limit_seconds = max(limit_seconds, resolution_seconds / BUSY_SHARE)
        self._span: Optional[tuple[float, float]] = None  # (when, cpu seconds) the waiting began
        self._last: Optional[tuple[float, float]] = None  # (when, cpu seconds) of the last look

    @property
    def waited(self) -> float:
        """How long the current span of waiting has lasted, at the last look."""
        return 0.0 if self._span is None or self._last is None else self._last[0] - self._span[0]

    def observe(self, sample: Optional[TreeSample], now: float) -> bool:
        """Record one look at *now*; ``True`` once the tree has only waited for the limit."""
        last, self._last = self._last, None if sample is None else (now, sample.cpu_seconds)
        if sample is None or not sample.waiting_leaf:
            self._span = None
            return False
        if last is not None and now - last[0] >= MIN_SAMPLE_SECONDS and _busy(last, now, sample.cpu_seconds):
            self._span = None
        if self._span is None:
            self._span = (now, sample.cpu_seconds)
            return False
        if now - self._span[0] < self.limit_seconds:
            return False
        if _busy(self._span, now, sample.cpu_seconds):
            self._span = (now, sample.cpu_seconds)
            return False
        return True


def _busy(since: tuple[float, float], now: float, cpu_seconds: float) -> bool:
    """Whether the tree used more than ``BUSY_SHARE`` of a core from *since* to *now*.

    Processes that exited take their CPU with them, so a drop counts as no work at all.
    """
    return now > since[0] and max(cpu_seconds - since[1], 0.0) / (now - since[0]) > BUSY_SHARE


def interval_for(limit_seconds: float) -> float:
    """How often to look: four times within the limit, at most every 30 seconds, at least every 0.1."""
    return max(0.1, min(30.0, limit_seconds / 4))


def _stop(process: subprocess.Popen) -> None:
    """End the session's process group: SIGTERM, a grace period, then SIGKILL for what's left."""
    try:
        os.killpg(process.pid, signal.SIGTERM)
    except (ProcessLookupError, PermissionError):  # macOS answers EPERM for a group of zombies
        return
    try:
        process.wait(timeout=STOP_GRACE_SECONDS)
    except subprocess.TimeoutExpired:
        pass
    try:
        os.killpg(process.pid, signal.SIGKILL)
    except (ProcessLookupError, PermissionError):
        pass
    process.wait()


Launcher = Callable[[str, Path, Optional[Mapping[str, str]], float], int]


def watching_launcher(
    limit_seconds: float,
    *,
    interval_seconds: Optional[float] = None,
    list_processes: Callable[[], Optional[list[Proc]]] = read_processes,
    resolution_seconds: float = CPU_RESOLUTION_SECONDS,
    clock: Callable[[], float] = time.monotonic,
) -> Launcher:
    """A ``run_next.Launcher`` that runs the agent command and stops it once it has only waited for *limit_seconds*.

    It runs the command as ``launch_in_place`` does, in one shell with the timeout, but in a process
    group of its own, so stopping it, at the timeout, for waiting or on an interrupt, stops everything
    it started. Raises ``RunnerWaiting`` when it stops the session for waiting, and
    ``subprocess.TimeoutExpired`` when the timeout passes. A session that exits keeps whatever it
    left running in the background, as before.
    """
    interval = interval_for(limit_seconds) if interval_seconds is None else interval_seconds

    def launch(command: str, cwd: Path, env: Optional[Mapping[str, str]], timeout_seconds: float) -> int:
        process = subprocess.Popen(command, cwd=cwd, shell=True, env=env, start_new_session=True)
        started = clock()
        watch = Watch(limit_seconds, resolution_seconds)
        try:
            while True:
                remaining = timeout_seconds - (clock() - started)
                try:
                    return process.wait(timeout=max(min(interval, remaining), 0.0))
                except subprocess.TimeoutExpired:
                    pass
                now = clock()
                if now - started >= timeout_seconds:
                    raise subprocess.TimeoutExpired(command, timeout_seconds)
                processes = list_processes()
                sample = None if processes is None else sample_tree(processes, process.pid)
                if watch.observe(sample, now):
                    raise RunnerWaiting(watch.waited, now - started)
        except BaseException:
            if process.poll() is None:
                _stop(process)
            raise

    return launch
