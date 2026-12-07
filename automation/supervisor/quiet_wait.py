"""Stop a runner session that is only waiting for the machine to quiet down (``--quiet-wait-limit``).

A runner on a loaded machine sometimes stops working and polls instead: ``sleep`` in a loop, or a
read of the load average, until the machine is less busy. Nothing it waits for is part of the
slice, and the session spends its budget and the slice's timeout doing nothing. With a limit set,
``run_next`` watches the runner's session and stops it when, for that many seconds without a
break, the session has a leaf process that is such a wait and the session uses almost no CPU.
The session is then started once more, with ``RESTART_NOTE`` added to its prompt. If the second
session waits too, the slice fails with ``runner_waited_for_quiet_machine``.

The session is the runner's process tree (its descendants by parent pid) together with every
process still in the runner's own process group, and their descendants. So a worker that was
double-forked or daemonized out of the tree, but kept the group, is still the session's.

What counts as waiting is deliberately narrow:

- a *leaf* of the session (a process with no child of its own) runs ``sleep``, or reads the load
  average (``uptime``, ``vm.loadavg``, ``/proc/loadavg``, a ``getloadavg(`` call);
- the whole session, the runner included, used less than ``BUSY_SHARE`` of one core since the last look.

A runner thinking (no child at all), running tests on this machine (a busy process in the
session) or waiting on a model call with an idle helper beside it (no waiting leaf) is not
counted. Work the supervisor can't see is a limit: a process that left both the tree and the
group (``setsid``, a service manager), a Docker container (its processes are the Docker daemon's
children, not the runner's), or a remote CI job. A runner that runs such work and polls it with
``sleep`` looks idle and is stopped. Don't set the flag for slices that work that way, or give it a
limit longer than that work takes.

Every look reads the process list once: from ``/proc`` on Linux, from ``ps`` elsewhere. When it
can't be read, that look counts as not waiting. A span is judged only once it is long enough to
measure ``BUSY_SHARE`` of a core at the list's CPU resolution.

The runner runs in a session of its own, so it can be stopped whole: every process group in it,
again and again until none is left (``stop_session``). Being outside the supervisor's process
group, it would no longer die with the supervisor, so the launcher keeps that guarantee three ways.
While it waits, SIGTERM and SIGHUP stop the runner before the supervisor's own handling of the
signal (by default, ending it) goes ahead. While a stop runs, SIGINT, SIGTERM and SIGHUP are held
and delivered once it is done (``held_signals``), so a second Ctrl-C can't cut it short. For what
no handler sees, such as SIGKILL, a small guard process, started before the runner, holds a pipe
from the supervisor and stops the runner when the pipe closes without the supervisor saying the
session is over; the supervisor says so only once the session exited or a stop saw nothing of it
left. The guard's own limits are in ``_Guard``.

Two effects of the runner's own session that the flag doesn't change:

- **Ctrl-Z** (SIGTSTP) reaches only the supervisor, which is in the terminal's foreground group:
  the supervisor is suspended and the runner keeps working, unwatched and with no timeout, until
  the supervisor is resumed (``fg``). Stop the run with Ctrl-C instead.
- **What a session leaves behind** when it exits normally keeps running, as without the flag, but
  a later Ctrl-C or a closing terminal no longer reaches it, since it isn't in the terminal's group.

The CPU count errs towards busy: a reaped child's CPU can be counted both in its parent
(``ps -S``, ``cutime``) and by ``CpuTally`` as a process that exited. That can only make a session
look busier than it was, so it can delay a stop, never cause one.
"""

from __future__ import annotations

import os
import re
import shlex
import shutil
import signal
import subprocess
import sys
import threading
import time
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable, Generator, Iterable, Mapping, Optional

# The tree may use this share of one core and still count as waiting: polling the load costs a little.
BUSY_SHARE = 0.05
# Two looks closer than this are too close to compare CPU, which is counted in steps of 10 ms or more.
MIN_SAMPLE_SECONDS = 2.0
# How long a stopped session gets to exit after SIGTERM before what's left of it is killed.
STOP_GRACE_SECONDS = 5.0
# How often a stop looks again for what's left, and how many SIGKILL rounds it makes at most.
STOP_POLL_SECONDS = 0.2
KILL_ROUNDS = 20
WAIT_PROGRAMS = frozenset({"sleep"})
LOAD_PROGRAMS = frozenset({"uptime"})
LOAD_SOURCES = frozenset({"/proc/loadavg", "vm.loadavg"})
LOAD_CALL = re.compile(r"\bgetloadavg\s*\(")
# Signals that end the supervisor by default, which a terminal closing or a job runner stopping sends.
FATAL_SIGNALS = (signal.SIGTERM, signal.SIGHUP)
# Signals held while a stop or the runner's start is under way, so they can't cut it short (``held_signals``).
HELD_SIGNALS = (signal.SIGINT, signal.SIGTERM, signal.SIGHUP)

RESTART_NOTE = (
    "## The supervisor restarted this session\n\n"
    "The supervisor stopped this slice's previous session because it was only waiting for the machine to "
    "become less busy. Don't wait for the machine, and don't poll the load average or sleep until it drops. "
    "Run each validation now, with less parallelism if its tool allows it, and if one fails or can't be run "
    "honestly, say so in the handoff. If the previous session wrote a handoff, the supervisor moved it aside "
    "and won't read it: check what is already committed, then write this session's own handoff. If this "
    "session only waits too, the slice fails."
)


@dataclass(frozen=True)
class Proc:
    """One process: its pid, its parent, the CPU seconds it has used, its command line and its process group.

    *pgid* is 0 when it isn't known. A *zombie* has exited and only waits to be reaped.
    """

    pid: int
    ppid: int
    cpu_seconds: float
    command: str
    pgid: int = 0
    zombie: bool = False


@dataclass(frozen=True)
class TreeSample:
    """One look at the runner's session: whether a leaf is a wait, and the CPU seconds the session has used."""

    waiting_leaf: bool
    cpu_seconds: float


class RunnerWaiting(Exception):
    """The session was stopped: it only waited for *waited_seconds*; *elapsed_seconds* after it started, it was gone."""

    def __init__(self, waited_seconds: float, elapsed_seconds: float) -> None:
        super().__init__(
            f"The runner's session only waited for the machine to quiet down for {waited_seconds:.0f} seconds, "
            "so the supervisor stopped it."
        )
        self.waited_seconds = waited_seconds
        self.elapsed_seconds = elapsed_seconds


class RunnerWaitedAgain(Exception):
    """The restarted session only waited too."""


class RunnerSignalled(Exception):
    """The supervisor got a signal while the runner ran, stopped the runner, and its own handler let it go on."""

    def __init__(self, signum: int) -> None:
        super().__init__(f"The supervisor got {signal.Signals(signum).name} while the runner ran, so it stopped the runner.")
        self.signum = signum


class _Signalled(BaseException):
    """Raised by the launcher's handler where the supervisor waits, so the runner is stopped first."""

    def __init__(self, signum: int) -> None:
        super().__init__(signum)
        self.signum = signum


_CPU = re.compile(r"^(?:(\d+)-)?(?:(\d+):)?(\d+):(\d+(?:\.\d+)?)$")


def cpu_seconds(text: str) -> float:
    """``ps``'s ``time`` column in seconds: ``m:ss.cc`` on macOS, ``[dd-]hh:mm:ss`` with procps."""
    match = _CPU.match(text.strip())
    if match is None:
        raise ValueError(f"not a CPU time: {text!r}")
    days, hours, minutes, seconds = match.groups()
    return int(days or 0) * 86400 + int(hours or 0) * 3600 + int(minutes) * 60 + float(seconds)


PS_FORMAT = "pid=,ppid=,pgid=,stat=,time=,command="


def parse_ps(text: str) -> list[Proc]:
    """Rows of ``ps -A -o pid=,ppid=,pgid=,stat=,time=,command=``; a row that doesn't read is skipped."""
    rows: list[Proc] = []
    for line in text.splitlines():
        parts = line.split(None, 5)
        if len(parts) < 5:
            continue
        try:
            rows.append(
                Proc(
                    int(parts[0]),
                    int(parts[1]),
                    cpu_seconds(parts[4]),
                    parts[5] if len(parts) > 5 else "",
                    pgid=int(parts[2]),
                    zombie=parts[3].startswith("Z"),
                )
            )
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
    one, so on Linux the supervisor reads ``/proc/<pid>/stat`` itself. A process's CPU includes
    the children it has reaped, as ``ps -S`` counts it. A process that exits between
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
            state, ppid, pgid = fields[0], int(fields[1]), int(fields[2])
            # utime, stime, and cutime and cstime: the children it has reaped, as ps -S counts them.
            ticks_used = sum(int(field) for field in fields[11:15])
        except (IndexError, ValueError):
            continue
        command = cmdline.replace(b"\0", b" ").decode(errors="replace").strip()
        rows.append(
            Proc(
                int(name),
                ppid,
                ticks_used / ticks,
                command or f"({stat[opened + 1 : closed]})",
                pgid=pgid,
                zombie=state in ("Z", "X"),
            )
        )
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
            # -S sums the CPU of exited children into their parent: short-lived work between looks counts.
            [ps, "-A", "-S", "-o", PS_FORMAT],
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
    """Whether a leaf's command line is a wait: it runs ``sleep`` or reads the load average.

    ``sleep`` or ``uptime`` may be any word of the line, as a program name, so a shell loop such as
    ``while uptime; do sleep 30; done`` still counts in the moment between two of its children;
    ``logs/uptime.log`` or ``sleepy-tool`` doesn't. macOS shows a process that is starting or
    ending as ``(sleep)``.
    """
    if LOAD_CALL.search(command):
        return True
    stripped = command.strip()
    if stripped.startswith("(") and stripped.endswith(")"):
        stripped = stripped[1:-1]
    try:
        words = shlex.split(stripped)
    except ValueError:
        words = stripped.split()
    for word in words:
        bare = word.strip(";&|()")
        if bare in LOAD_SOURCES or Path(bare).name in WAIT_PROGRAMS | LOAD_PROGRAMS:
            return True
    return False


def members(processes: Iterable[Proc], pids: Iterable[int], groups: Iterable[int]) -> list[Proc]:
    """The processes whose pid is in *pids* or whose group is in *groups*, and every descendant of those."""
    rows = list(processes)
    wanted_pids, wanted_groups = set(pids), set(groups)
    children: dict[int, list[Proc]] = {}
    for proc in rows:
        children.setdefault(proc.ppid, []).append(proc)
    found: dict[int, Proc] = {}
    pending = [proc for proc in rows if proc.pid in wanted_pids or proc.pgid in wanted_groups]
    while pending:
        proc = pending.pop()
        if proc.pid in found:
            continue
        found[proc.pid] = proc
        pending.extend(children.get(proc.pid, []))
    return list(found.values())


class CpuTally:
    """The CPU seconds a session has used, look after look, keeping what a process that exited last showed.

    A worker that exits takes its CPU out of the listing, unless the session reaped it (``ps -S``),
    so without this a span in which it worked and then exited would look idle.
    """

    def __init__(self) -> None:
        self._last: dict[int, float] = {}
        self._gone = 0.0

    def total(self, session: Iterable[Proc]) -> float:
        now = {proc.pid: proc.cpu_seconds for proc in session}
        self._gone += sum(cpu for pid, cpu in self._last.items() if pid not in now)
        self._last = now
        return self._gone + sum(now.values())


def sample_tree(processes: list[Proc], root: int, tally: Optional[CpuTally] = None) -> Optional[TreeSample]:
    """The runner's session under *root*, or ``None`` when *root* isn't listed or is alone in it.

    The session is *root*'s descendants and the processes in *root*'s group (``start_new_session``
    makes the runner its group's leader), with theirs. *root* itself is never a leaf. With a
    *tally*, the CPU seconds include those of the session's processes that exited since its first look.
    """
    session = members(processes, {root}, {root})
    if not any(proc.pid == root for proc in session) or len(session) == 1:
        return None
    parents = {proc.ppid for proc in session}
    leaves = [proc for proc in session if proc.pid != root and proc.pid not in parents]
    return TreeSample(
        waiting_leaf=any(is_wait(leaf.command) for leaf in leaves),
        cpu_seconds=sum(proc.cpu_seconds for proc in session) if tally is None else tally.total(session),
    )


class Watch:
    """How long a runner's session has only waited, from one look to the next.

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
        """Record one look at *now*; ``True`` once the session has only waited for the limit."""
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
    """Whether the session used more than ``BUSY_SHARE`` of a core from *since* to *now*.

    Processes that exited take their CPU with them, so a drop counts as no work at all.
    """
    return now > since[0] and max(cpu_seconds - since[1], 0.0) / (now - since[0]) > BUSY_SHARE


def interval_for(limit_seconds: float) -> float:
    """How often to look: four times within the limit, at most every 30 seconds, at least every 0.1."""
    return max(0.1, min(30.0, limit_seconds / 4))


def _signal_group(pgid: int, signum: int) -> None:
    try:
        os.killpg(pgid, signum)
    except (ProcessLookupError, PermissionError):  # gone, or (macOS) a group of zombies
        pass


def stop_session(
    root: int,
    *,
    reap: Callable[[], object] = lambda: None,
    list_processes: Callable[[], Optional[list[Proc]]] = read_processes,
    grace_seconds: float = STOP_GRACE_SECONDS,
    poll_seconds: float = STOP_POLL_SECONDS,
    clock: Callable[[], float] = time.monotonic,
    signal_group: Callable[[int, int], None] = _signal_group,
) -> bool:
    """End the runner's session in *root*'s group: every process group in it, SIGTERM, a grace period, then SIGKILL.

    ``True`` once a listing shows nothing of the session left, ``False`` when that can't be confirmed.

    A runner's tools may run commands in process groups of their own (Claude Code's Bash tool
    does), so the session's group alone isn't enough. Each look lists the session (``members``):
    the processes in the groups it holds, and their descendants, starting from *root*'s group
    (``start_new_session`` makes the runner its leader). After each look it holds only what that
    look found alive: a pid or a group with no live member is dropped, so a number the system gives
    to an unrelated process later is never signalled. Each held group is signalled, never the
    caller's own. After SIGTERM it looks again until nothing is left or *grace_seconds* pass, then
    sends SIGKILL to what is left, round after round, until nothing is. *reap* collects *root* when
    it is the caller's child, so it doesn't linger as a zombie. With no listing, the groups last
    seen are signalled again. A pid can still be reused in the moment between a look and its
    signal; that window is a listing's length, not the stop's.
    """
    own_group = os.getpgrp()
    held_pids: set[int] = set()
    held_groups: set[int] = {root}

    def look() -> Optional[list[Proc]]:
        nonlocal held_pids, held_groups
        reap()
        try:
            listed = list_processes()
        except Exception:  # noqa: BLE001 - a listing that breaks is no listing; the stop goes on
            listed = None
        if listed is None:
            return None
        found = [proc for proc in members(listed, held_pids, held_groups) if not proc.zombie]
        held_pids = {proc.pid for proc in found}
        held_groups = {proc.pgid for proc in found if proc.pgid > 0}
        return found

    def send(found: Optional[list[Proc]], signum: int) -> None:
        for group in held_groups - {own_group}:
            signal_group(group, signum)
        for proc in found or []:
            if proc.pgid <= 0 or proc.pgid == own_group:
                try:
                    os.kill(proc.pid, signum)
                except (ProcessLookupError, PermissionError):
                    pass

    found = look()
    send(found, signal.SIGTERM)  # an empty look holds no group, so nothing is sent
    deadline = clock() + grace_seconds
    while clock() < deadline:
        time.sleep(poll_seconds)
        found = look()
        if found == []:
            return True
    for _ in range(KILL_ROUNDS):
        send(found, signal.SIGKILL)
        time.sleep(min(poll_seconds, 0.05))
        found = look()
        if found == []:
            return True
    return False


@contextmanager
def held_signals() -> Generator[None, None, None]:
    """Hold SIGINT, SIGTERM and SIGHUP for the body, then deliver each that came, once, in order.

    A stop, or the runner's start, must not be cut short by a signal: a second Ctrl-C while a slow
    stop runs would otherwise leave the runner going without a supervisor. While held, a signal is
    only noted. At the end the previous handlers are put back and each signal that came is raised
    again, so it does then what it would have done. A signal the supervisor ignores stays ignored.
    Only the main thread can set handlers; elsewhere nothing is held.
    """
    if threading.current_thread() is not threading.main_thread():
        yield
        return
    came: list[int] = []

    def note(signum: int, frame: object) -> None:
        if signum not in came:
            came.append(signum)

    previous: dict[int, Any] = {}
    try:
        for signum in HELD_SIGNALS:
            current = signal.getsignal(signum)
            if current is not None and current != signal.SIG_IGN:
                previous[signum] = current
                signal.signal(signum, note)
        yield
    finally:
        for signum, old in previous.items():
            signal.signal(signum, old)
        for signum in came:
            signal.raise_signal(signum)


def _stop(process: subprocess.Popen, list_processes: Callable[[], Optional[list[Proc]]], grace_seconds: float) -> bool:
    """Stop the session *process* leads (``stop_session``) and reap it; ``True`` once it is confirmed gone.

    Callers hold signals around it (``held_signals``) and record the result inside that block, so a
    signal delivered when the block ends can't lose it.
    """
    gone = stop_session(process.pid, reap=process.poll, list_processes=list_processes, grace_seconds=grace_seconds)
    if process.poll() is None:
        _signal_group(process.pid, signal.SIGKILL)
    process.wait()
    return gone


@contextmanager
def _signals_stop_the_runner() -> Generator[None, None, None]:
    """While the runner runs, SIGTERM and SIGHUP raise ``_Signalled`` where the supervisor waits.

    Only the first such signal raises. The stop that follows runs with every signal held
    (``held_signals``), so neither a second one nor a Ctrl-C can cut it short. A signal the
    supervisor ignores stays ignored, and the old handlers are put back when the session ends. Only
    the main thread can set handlers; elsewhere nothing changes.
    """
    if threading.current_thread() is not threading.main_thread():
        yield
        return
    caught: list[int] = []

    def handler(signum: int, frame: object) -> None:
        if not caught:
            caught.append(signum)
            raise _Signalled(signum)

    previous: dict[int, Any] = {}
    try:
        for signum in FATAL_SIGNALS:
            current = signal.getsignal(signum)
            if current is not None and current != signal.SIG_IGN:
                previous[signum] = current
                signal.signal(signum, handler)
        yield
    finally:
        for signum, old in previous.items():
            signal.signal(signum, old)


GUARD_FLAG = "--guard"


class _Guard:
    """A process that stops the runner's session if the supervisor can't, or dies before it does.

    It reads a pipe whose only write end is the supervisor's. It is started before the runner;
    ``watch`` then sends it the runner's pid. ``release(confirmed=True)`` sends one more byte, and
    the guard exits without stopping anything. A pipe that closes without that byte means the
    supervisor died (even by SIGKILL) or couldn't confirm the session gone, and the guard then
    stops the session (``stop_session``). It runs in a session of its own, so whatever ends the
    supervisor's process group doesn't end it too.

    Its limits: a SIGKILL to the supervisor between the runner's start and ``watch``, a moment
    of one system call, leaves the runner unguarded; and a guard that dies (killed by hand, say)
    is not noticed, so the supervisor's own stop is then the only one.
    """

    def __init__(self, process: subprocess.Popen, write_end: int) -> None:
        self._process = process
        self._write_end: Optional[int] = write_end

    @classmethod
    def start(cls) -> Optional[_Guard]:
        if not sys.executable:
            return None
        read_end, write_end = os.pipe()
        try:
            process = subprocess.Popen(
                [sys.executable, "-I", str(Path(__file__).resolve()), GUARD_FLAG],
                stdin=read_end,
                stdout=subprocess.DEVNULL,
                start_new_session=True,
            )
        except OSError:
            os.close(write_end)
            return None
        finally:
            os.close(read_end)
        return cls(process, write_end)

    def watch(self, root: int) -> None:
        """Tell the guard which session to stop if the supervisor goes."""
        self._send(f"{root}\n".encode())

    def _send(self, data: bytes) -> None:
        if self._write_end is None:
            return
        try:
            os.write(self._write_end, data)
        except OSError:
            pass

    def release(self, *, confirmed: bool) -> None:
        """The session is over. Confirmed gone or exited, the guard exits; else it stops the session itself.

        A confirmed release waits for the guard to exit, at most 10 seconds.
        """
        if confirmed:
            self._send(b"x")
        if self._write_end is not None:
            os.close(self._write_end)
            self._write_end = None
        if not confirmed:
            return  # the guard is stopping the session in a session of its own; it isn't waited for
        try:
            self._process.wait(timeout=10)
        except subprocess.TimeoutExpired:
            self._process.kill()
            self._process.wait()


def guard_main() -> int:
    """The guard's own process: read the runner's pid, then the supervisor's word or its end; stop the session on the latter."""
    for signum in (signal.SIGHUP, signal.SIGINT):
        signal.signal(signum, signal.SIG_IGN)
    line = sys.stdin.buffer.readline()
    if not line.strip().isdigit():
        return 0  # the supervisor went before the runner started, or never named it
    if sys.stdin.buffer.read(1):
        return 0
    stop_session(int(line))
    return 0


Launcher = Callable[[str, Path, Optional[Mapping[str, str]], float], int]


def watching_launcher(
    limit_seconds: float,
    *,
    interval_seconds: Optional[float] = None,
    list_processes: Callable[[], Optional[list[Proc]]] = read_processes,
    resolution_seconds: float = CPU_RESOLUTION_SECONDS,
    grace_seconds: float = STOP_GRACE_SECONDS,
    clock: Callable[[], float] = time.monotonic,
) -> Launcher:
    """A ``run_next.Launcher`` that runs the agent command and stops it once it has only waited for *limit_seconds*.

    It runs the command as ``launch_in_place`` does, in one shell with the timeout, but in a session
    of its own, so stopping it, at the timeout, for waiting or on an interrupt, stops everything it
    started (``stop_session``). It has no controlling terminal. Raises ``RunnerWaiting`` once the
    stopped session is gone, ``subprocess.TimeoutExpired`` when the timeout passes. A session that
    exits keeps whatever it left running in the background, as before.

    SIGTERM or SIGHUP while it runs stops the runner, then gets the supervisor's own handling, by
    default its end, as before; if a handler of the supervisor's lets it go on, ``RunnerSignalled``
    is raised. While a stop runs, and while the runner starts, SIGINT, SIGTERM and SIGHUP are held
    (``held_signals``) and delivered after it. A guard process (``_Guard``) stops the runner if the
    supervisor dies any other way, or if a stop can't confirm the session gone.
    """
    interval = interval_for(limit_seconds) if interval_seconds is None else interval_seconds

    def watch_session(command: str, cwd: Path, env: Optional[Mapping[str, str]], timeout_seconds: float) -> int:
        process: Optional[subprocess.Popen] = None
        guard: Optional[_Guard] = None
        stopped = False
        # Whether the session is known to be over: it exited, or a stop saw nothing of it left.
        over = False
        try:
            guard = _Guard.start()
            # Held, so no signal lands between the runner's start and the guard's knowing it.
            with held_signals():
                process = subprocess.Popen(command, cwd=cwd, shell=True, env=env, start_new_session=True)
                if guard is not None:
                    guard.watch(process.pid)
            started = clock()
            watch = Watch(limit_seconds, resolution_seconds)
            tally = CpuTally()
            while True:
                remaining = timeout_seconds - (clock() - started)
                try:
                    exit_code = process.wait(timeout=max(min(interval, remaining), 0.0))
                except subprocess.TimeoutExpired:
                    pass
                else:
                    over = True
                    return exit_code
                now = clock()
                if now - started >= timeout_seconds:
                    raise subprocess.TimeoutExpired(command, timeout_seconds)
                processes = list_processes()
                sample = None if processes is None else sample_tree(processes, process.pid, tally)
                if watch.observe(sample, now):
                    waited = watch.waited
                    stopped = True
                    with held_signals():
                        over = _stop(process, list_processes, grace_seconds)
                    # Measured once the session is gone, so a restart's timeout is what is really left.
                    raise RunnerWaiting(waited, clock() - started)
        except BaseException:
            if process is not None and not stopped:
                stopped = True
                with held_signals():
                    over = _stop(process, list_processes, grace_seconds)
            raise
        finally:
            if guard is not None:
                guard.release(confirmed=over or process is None)

    def launch(command: str, cwd: Path, env: Optional[Mapping[str, str]], timeout_seconds: float) -> int:
        try:
            with _signals_stop_the_runner():
                return watch_session(command, cwd, env, timeout_seconds)
        except _Signalled as caught:
            # The runner is stopped and the old handler is back: the signal now does what it did before.
            signal.raise_signal(caught.signum)
            raise RunnerSignalled(caught.signum) from None

    return launch


if __name__ == "__main__" and sys.argv[1:2] == [GUARD_FLAG]:
    sys.exit(guard_main())
