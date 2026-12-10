"""``quiet_wait``: a runner session that only waits for the machine to quiet down is stopped.

The pure parts (reading ``ps``, judging a process tree, the watch's clock) are tested on made-up
samples. The launcher is tested on real shell commands, with a short limit and interval.
"""

from __future__ import annotations

import os
import shlex
import signal
import subprocess
import sys
import threading
import time
from pathlib import Path
from typing import Callable

import pytest

from automation.supervisor import quiet_wait
from automation.supervisor.quiet_wait import Proc, TreeSample
from automation.tests.process_cleanup import kill_processes_naming

ROOT = 100
REPO_ROOT = Path(__file__).resolve().parents[2]
# A loop a test's runner can't outlive by much, even when nothing stops it.
BOUNDED_SLEEP_LOOP = "i=0; while [ $i -lt 120 ]; do sleep 1; i=$((i+1)); done"


def procs(*rows: tuple[int, int, float, str]) -> list[Proc]:
    """Rows in the runner's own session: each process's group is the runner's (``ROOT``)."""
    return [Proc(pid, ppid, cpu, command, pgid=ROOT) for pid, ppid, cpu, command in rows]


@pytest.fixture
def reaper(tmp_path):
    """Whatever happens in the test, nothing it started (every command line names its tmp_path) outlives it."""
    yield tmp_path
    kill_processes_naming(tmp_path)


# --- reading ps -------------------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("text", "seconds"),
    [
        ("0:00.03", 0.03),  # macOS
        ("1:02.50", 62.5),
        ("00:00:07", 7.0),  # Linux procps
        ("01:02:03", 3723.0),
        ("2-01:00:00", 2 * 86400 + 3600.0),
    ],
)
def test_cpu_time_is_read_in_both_ps_formats(text, seconds):
    assert quiet_wait.cpu_seconds(text) == pytest.approx(seconds)


def test_ps_rows_are_parsed_and_garbage_is_skipped():
    text = (
        "  100     1   100 Ss   0:00.10 /bin/sh -c run agent\n"
        "  101   100   100 S    0:00.00 sleep 30\n"
        "  102   100   102 Z    0:00.01 (sh)\n"
        "not a row\n\n  7 x 7 S 0:00 bad\n"
    )

    assert quiet_wait.parse_ps(text) == [
        Proc(100, 1, 0.1, "/bin/sh -c run agent", pgid=100),
        Proc(101, 100, 0.0, "sleep 30", pgid=100),
        Proc(102, 100, 0.01, "(sh)", pgid=102, zombie=True),
    ]


def test_an_unreadable_cpu_time_skips_the_row():
    assert quiet_wait.parse_ps("100 1 100 S ??? sleep 3\n") == []


# --- what counts as waiting -------------------------------------------------------------------------


@pytest.mark.parametrize(
    "command",
    [
        "sleep 30",
        "/bin/sleep 5",
        "(sleep)",
        "sh -c while :; do sleep 30; done",
        "uptime",
        "sysctl -n vm.loadavg",
        "cat /proc/loadavg",
        "python3 -c import os; print(os.getloadavg())",
    ],
)
def test_sleeping_and_reading_the_load_are_waits(command):
    assert quiet_wait.is_wait(command)


@pytest.mark.parametrize(
    "command",
    [
        "python3 -m pytest -q",
        "sleepy-tool run",
        "make check",
        "git status",
        "",
        # A load probe's name inside another word or path is not a probe.
        "tail -f logs/uptime.log",
        "cat notes/loadavg.md",
        "grep -rn getloadavg src",
        "./uptime-report --since 1h",
    ],
)
def test_work_is_not_a_wait(command):
    assert not quiet_wait.is_wait(command)


def test_a_tree_of_only_the_runner_says_nothing():
    assert quiet_wait.sample_tree(procs((ROOT, 1, 0.0, "sh -c agent")), ROOT) is None


def test_a_runner_not_in_the_listing_says_nothing():
    assert quiet_wait.sample_tree(procs((5, 1, 0.0, "sleep 3")), ROOT) is None


def test_a_sleeping_leaf_is_a_wait_and_the_tree_cpu_is_summed():
    rows = procs(
        (ROOT, 1, 1.0, "node claude"),
        (101, ROOT, 0.5, "/bin/bash -c while uptime; do sleep 30; done"),
        (102, 101, 0.0, "sleep 30"),
        (103, ROOT, 2.0, "node mcp-server"),  # an idle helper is a leaf too, and isn't a wait
    ) + [Proc(200, 1, 9.0, "sleep 999", pgid=200)]  # not the runner's

    assert quiet_wait.sample_tree(rows, ROOT) == TreeSample(waiting_leaf=True, cpu_seconds=3.5)


def test_a_tree_with_no_waiting_leaf_is_not_waiting():
    rows = procs((ROOT, 1, 0.0, "sh -c agent"), (101, ROOT, 4.0, "python3 -m pytest -q"))

    assert quiet_wait.sample_tree(rows, ROOT) == TreeSample(waiting_leaf=False, cpu_seconds=4.0)


def test_a_sleep_with_children_is_not_a_leaf():
    rows = procs((ROOT, 1, 0.0, "sh"), (101, ROOT, 0.0, "sleep 5"), (102, 101, 0.0, "python3 -m pytest"))

    assert quiet_wait.sample_tree(rows, ROOT) == TreeSample(waiting_leaf=False, cpu_seconds=0.0)


def test_a_worker_that_left_the_tree_but_not_the_session_group_is_counted():
    # ``( busy & )``: the subshell exits, so the worker's parent is init, but it is still in the
    # runner's process group. Its CPU is the runner's work, and its children are the runner's too.
    rows = procs(
        (ROOT, 1, 0.0, "sh -c agent"),
        (101, ROOT, 0.0, "sleep 1"),
        (300, 1, 7.0, "python3 busy.py"),
        (301, 300, 0.5, "python3 -m pytest"),
    ) + [Proc(400, 1, 9.0, "sleep 999", pgid=400)]  # in a group of its own: not the runner's

    assert quiet_wait.sample_tree(rows, ROOT) == TreeSample(waiting_leaf=True, cpu_seconds=7.5)


def test_a_group_member_alone_still_makes_a_tree():
    rows = procs((ROOT, 1, 0.0, "sh -c agent"), (300, 1, 0.0, "sleep 30"))

    assert quiet_wait.sample_tree(rows, ROOT) == TreeSample(waiting_leaf=True, cpu_seconds=0.0)


def test_a_child_in_a_group_of_its_own_is_still_the_runners():
    # Claude Code's Bash tool runs each command in a process group of its own.
    rows = procs((ROOT, 1, 0.0, "node claude")) + [Proc(101, ROOT, 0.2, "sleep 600", pgid=101)]

    assert quiet_wait.sample_tree(rows, ROOT) == TreeSample(waiting_leaf=True, cpu_seconds=0.2)


def test_members_follow_groups_and_descendants():
    rows = [
        Proc(10, 1, 0.0, "sh", pgid=10),
        Proc(11, 10, 0.0, "tool", pgid=11),
        Proc(12, 11, 0.0, "child of tool", pgid=11),
        Proc(13, 1, 0.0, "orphan in the tool's group", pgid=11),
        Proc(14, 1, 0.0, "stranger", pgid=14),
    ]

    assert sorted(proc.pid for proc in quiet_wait.members(rows, {10}, {10})) == [10, 11, 12]
    assert sorted(proc.pid for proc in quiet_wait.members(rows, {10}, {10, 11})) == [10, 11, 12, 13]


# --- /proc ------------------------------------------------------------------------------------------


def fake_proc(root: Path, pid: int, stat: str, cmdline: bytes) -> None:
    (root / str(pid)).mkdir()
    (root / str(pid) / "stat").write_text(stat)
    (root / str(pid) / "cmdline").write_bytes(cmdline)


def stat_line(pid: int, comm: str, ppid: int, utime: int, stime: int, *, pgrp: int = 1, state: str = "S") -> str:
    # Fields 3 to 15 of proc_pid_stat(5): state, ppid, pgrp, session, tty_nr, tpgid, flags, minflt,
    # cminflt, majflt, cmajflt, utime, stime; then more that the reader ignores.
    return f"{pid} ({comm}) {state} {ppid} {pgrp} 1 0 -1 0 0 0 0 0 {utime} {stime} 0 0 20 0 1 0 100 0 0\n"


def test_proc_rows_are_read_with_tick_resolution(tmp_path):
    fake_proc(tmp_path, 10, stat_line(10, "bash", 1, 150, 50, pgrp=10), b"bash\0-c\0sleep 30; true\0")
    # A comm may hold spaces and parentheses; the fields start after the last ')'.
    fake_proc(tmp_path, 11, stat_line(11, "a b) (c", 10, 3, 0, pgrp=10, state="Z"), b"")
    (tmp_path / "self").mkdir()
    (tmp_path / "12").mkdir()  # a process that exited between the listing and the read

    listed = quiet_wait.read_proc(tmp_path, ticks_per_second=100)
    assert listed is not None
    rows = sorted(listed, key=lambda proc: proc.pid)

    assert rows[0] == Proc(10, 1, 2.0, "bash -c sleep 30; true", pgid=10)
    assert (rows[1].pid, rows[1].ppid, rows[1].command, rows[1].pgid, rows[1].zombie) == (11, 10, "(a b) (c)", 10, True)
    assert rows[1].cpu_seconds == pytest.approx(0.03)
    assert len(rows) == 2


def test_proc_cpu_counts_the_children_a_process_has_reaped(tmp_path):
    # Fields 16 and 17, cutime and cstime: a make or a test runner's finished children are its work.
    line = stat_line(10, "make", 1, 100, 0, pgrp=10).replace(" 100 0 0 0 20 ", " 100 0 250 50 20 ", 1)
    fake_proc(tmp_path, 10, line, b"make\0check\0")

    listed = quiet_wait.read_proc(tmp_path, ticks_per_second=100)

    assert listed is not None and [proc.cpu_seconds for proc in listed] == [4.0]


def test_an_unreadable_proc_is_no_listing(tmp_path):
    assert quiet_wait.read_proc(tmp_path / "missing", ticks_per_second=100) is None


@pytest.mark.skipif(not Path("/proc/self/stat").exists(), reason="no /proc on this system")
def test_where_proc_exists_cpu_is_read_from_it():
    assert quiet_wait.CPU_RESOLUTION_SECONDS < 1.0
    rows = quiet_wait.read_processes()
    assert rows is not None and any(proc.pid == os.getpid() for proc in rows)


# --- the watch --------------------------------------------------------------------------------------


def waiting(cpu: float = 0.0) -> TreeSample:
    return TreeSample(waiting_leaf=True, cpu_seconds=cpu)


def test_the_watch_stops_after_the_limit_of_uninterrupted_waiting():
    watch = quiet_wait.Watch(limit_seconds=10)

    assert not watch.observe(waiting(), 0.0)
    assert not watch.observe(waiting(), 9.9)
    assert watch.observe(waiting(), 10.0)


@pytest.mark.parametrize("interruption", [None, TreeSample(waiting_leaf=False, cpu_seconds=0.0)])
def test_anything_but_waiting_starts_the_count_again(interruption):
    watch = quiet_wait.Watch(limit_seconds=10)
    watch.observe(waiting(), 0.0)
    watch.observe(waiting(), 8.0)

    assert not watch.observe(interruption, 9.0)
    assert not watch.observe(waiting(), 10.0)
    assert not watch.observe(waiting(), 19.9)
    assert watch.observe(waiting(), 20.0)


def test_a_busy_tree_with_a_sleeping_leaf_is_working_not_waiting():
    watch = quiet_wait.Watch(limit_seconds=10)
    watch.observe(waiting(cpu=0.0), 0.0)

    # One core-second of CPU in two seconds is work, whatever else sleeps beside it.
    assert not watch.observe(waiting(cpu=1.0), 2.0)
    assert not watch.observe(waiting(cpu=1.0), 11.0)  # the count began again at 2.0
    assert watch.observe(waiting(cpu=1.0), 12.0)


def test_work_between_close_looks_is_caught_over_the_span():
    watch = quiet_wait.Watch(limit_seconds=1)
    watch.observe(waiting(cpu=0.0), 0.0)
    watch.observe(waiting(cpu=0.3), 0.5)  # too close to the last look to judge

    assert not watch.observe(waiting(cpu=0.6), 1.0)  # 60% of a core over the span: the count begins again
    assert not watch.observe(waiting(cpu=0.6), 1.5)
    assert watch.observe(waiting(cpu=0.6), 2.0)


def test_ps_resolution_between_close_looks_isnt_work():
    watch = quiet_wait.Watch(limit_seconds=1)
    watch.observe(waiting(cpu=0.0), 0.0)

    assert not watch.observe(waiting(cpu=0.01), 0.1)  # 10% of a core between these two looks, 10 ms in all
    assert not watch.observe(waiting(cpu=0.01), 0.5)
    assert watch.observe(waiting(cpu=0.02), 1.0)
    assert watch.waited == pytest.approx(1.0)


def test_a_little_cpu_from_polling_the_load_is_still_waiting():
    watch = quiet_wait.Watch(limit_seconds=10)
    watch.observe(waiting(cpu=0.0), 0.0)

    assert not watch.observe(waiting(cpu=0.1), 5.0)  # 2% of a core
    assert watch.observe(waiting(cpu=0.2), 10.0)


def test_a_coarse_cpu_clock_never_judges_a_span_it_cant_measure():
    # procps ps counts CPU in whole seconds: a process busy for 0.9 s still shows 0. Until a span
    # is long enough for BUSY_SHARE of a core to show at that resolution, it can't be called idle.
    watch = quiet_wait.Watch(limit_seconds=0.5, resolution_seconds=1.0)
    watch.observe(waiting(cpu=0.0), 0.0)

    assert not watch.observe(waiting(cpu=0.0), 0.6)
    assert not watch.observe(waiting(cpu=0.0), 19.9)
    assert watch.observe(waiting(cpu=0.0), 20.0)


def test_a_fine_cpu_clock_keeps_short_limits():
    watch = quiet_wait.Watch(limit_seconds=0.5, resolution_seconds=0.01)
    watch.observe(waiting(cpu=0.0), 0.0)

    assert watch.observe(waiting(cpu=0.0), 0.5)


def test_the_tally_keeps_the_cpu_of_processes_that_exited():
    tally = quiet_wait.CpuTally()

    assert tally.total([Proc(1, 0, 0.5, "sh"), Proc(2, 1, 3.0, "busy")]) == 3.5
    assert tally.total([Proc(1, 0, 0.6, "sh")]) == pytest.approx(3.6)  # busy exited: its 3 s stay counted
    assert tally.total([Proc(1, 0, 0.6, "sh"), Proc(3, 1, 0.2, "sleep 1")]) == pytest.approx(3.8)


def test_cpu_from_exited_processes_vanishing_isnt_negative_work():
    watch = quiet_wait.Watch(limit_seconds=10)
    watch.observe(waiting(cpu=5.0), 0.0)

    assert watch.observe(waiting(cpu=0.0), 10.0)


# --- the launcher, on real processes ----------------------------------------------------------------
#
# Every test here takes ``reaper``: whatever the code under test does, the processes it started are
# killed when the test ends. Every loop is bounded too, so even a process nothing kills ends soon.


def alive(pid: int) -> bool:
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    rows = quiet_wait.read_processes() or []
    return not any(proc.pid == pid and proc.zombie for proc in rows)


def wait_gone(pid: int, seconds: float = 10.0) -> bool:
    deadline = time.monotonic() + seconds
    while time.monotonic() < deadline:
        if not alive(pid):
            return True
        time.sleep(0.1)
    return False


def wait_for(check: Callable[[], bool], seconds: float = 20.0) -> bool:
    deadline = time.monotonic() + seconds
    while time.monotonic() < deadline:
        if check():
            return True
        time.sleep(0.1)
    return False


def pid_from(path: Path, seconds: float = 20.0) -> int:
    deadline = time.monotonic() + seconds
    while time.monotonic() < deadline:
        if path.exists() and path.read_text().strip():
            return int(path.read_text())
        time.sleep(0.02)
    raise AssertionError(f"{path} never written")


def python(code: str, *args: object) -> str:
    """A shell word list running *code* with this interpreter; *args* (such as a pid file) name the test."""
    return " ".join(shlex.quote(str(word)) for word in (sys.executable, "-c", code, *args))


def test_a_runner_that_only_waits_is_stopped_with_its_process_group(reaper):
    launch = quiet_wait.watching_launcher(1.0, interval_seconds=0.1)
    pids = reaper / "pid"
    command = f"sh -c 'echo $$ > {pids}; {BOUNDED_SLEEP_LOOP}' & wait"

    started = time.monotonic()
    with pytest.raises(quiet_wait.RunnerWaiting) as raised:
        launch(command, reaper, None, 60.0)

    assert time.monotonic() - started < 15
    assert raised.value.waited_seconds >= 1.0
    assert raised.value.elapsed_seconds >= raised.value.waited_seconds
    assert wait_gone(pid_from(pids))  # the loop, a grandchild, is gone too


# A runner whose tool runs its command in a process group of its own, as Claude Code's Bash tool
# does, then waits on a model call: the tool's shell sleeps in a loop, and nothing else works.
TOOL_RUNNER = """
import subprocess, sys, time
pids, trap = sys.argv[1], sys.argv[2]
subprocess.Popen(["sh", "-c", trap + "echo $$ > " + pids + "; i=0; while [ $i -lt 120 ]; do sleep 1; i=$((i+1)); done"],
                 process_group=0)
time.sleep(120)
"""


@pytest.mark.parametrize("trap", ["", "trap '' TERM; "], ids=["plain", "ignores-sigterm"])
def test_stopping_a_session_stops_the_process_groups_its_tools_made(reaper, trap):
    launch = quiet_wait.watching_launcher(1.0, interval_seconds=0.1, grace_seconds=1.0)
    pids = reaper / "tool-pid"

    with pytest.raises(quiet_wait.RunnerWaiting):
        launch(python(TOOL_RUNNER, pids, trap), reaper, None, 60.0)

    tool = pid_from(pids)
    assert wait_gone(tool), "the tool's shell, in a process group of its own, survived the stop"


BUSY = """
import sys, time
end = time.time() + float(sys.argv[1])
while time.time() < end:
    pass
"""


def test_a_double_forked_worker_in_the_session_group_is_work_not_waiting(reaper):
    # The worker leaves the tree at once (its parent subshell exits), while the runner polls it
    # with sleep. Its CPU is still the session's: the runner is waiting on work, not on the machine.
    launch = quiet_wait.watching_launcher(2.0, interval_seconds=0.25)
    command = f"( {python(BUSY, 6, reaper)} & ); i=0; while [ $i -lt 7 ]; do sleep 1; i=$((i+1)); done; exit 5"

    assert launch(command, reaper, None, 60.0) == 5


def test_the_stop_grace_counts_in_the_elapsed_time(reaper):
    # A session that ignores SIGTERM keeps the supervisor waiting for the grace period, and the
    # restarted session's timeout is what's left after that.
    launch = quiet_wait.watching_launcher(0.5, interval_seconds=0.1, grace_seconds=1.5)

    with pytest.raises(quiet_wait.RunnerWaiting) as raised:
        launch(f"trap '' TERM; echo {reaper} >/dev/null; {BOUNDED_SLEEP_LOOP}", reaper, None, 60.0)

    assert raised.value.elapsed_seconds >= raised.value.waited_seconds + 1.5


def test_a_working_runner_is_left_alone(reaper):
    launch = quiet_wait.watching_launcher(0.5, interval_seconds=0.1)
    busy = python(BUSY, 2, reaper)

    assert launch(f"sleep 30 & {busy}; kill $!; exit 3", reaper, None, 60.0) == 3


def test_the_launcher_holds_a_coarse_cpu_clock_to_its_resolution(reaper):
    # A listing that shows no CPU at all, as procps ps does for under a second's work, can't stop
    # a session sooner than BUSY_SHARE of a core would show at that resolution (20 s at 1 s).
    def no_cpu() -> list[Proc]:
        rows = quiet_wait.read_processes()
        assert rows is not None
        return [Proc(proc.pid, proc.ppid, 0.0, proc.command, pgid=proc.pgid) for proc in rows]

    launch = quiet_wait.watching_launcher(0.3, interval_seconds=0.05, list_processes=no_cpu, resolution_seconds=1.0)

    assert launch(f"sleep 2; exit 4 # {reaper}", reaper, None, 60.0) == 4


def test_a_runner_that_exits_returns_its_exit_code(reaper):
    launch = quiet_wait.watching_launcher(5.0, interval_seconds=0.1)

    assert launch("exit 7", reaper, None, 60.0) == 7


def test_the_environment_and_directory_are_the_runners(reaper):
    launch = quiet_wait.watching_launcher(5.0, interval_seconds=0.1)

    assert (
        launch(
            'test "$(pwd -P)" = "$EXPECTED" && test "$MARK" = yes',
            reaper,
            {"EXPECTED": str(reaper.resolve()), "MARK": "yes", "PATH": os.environ["PATH"]},
            60.0,
        )
        == 0
    )


def test_the_timeout_still_applies_and_stops_the_group(reaper):
    launch = quiet_wait.watching_launcher(100.0, interval_seconds=0.1)
    pids = reaper / "pid"

    with pytest.raises(subprocess.TimeoutExpired):
        launch(
            python('import os, sys, time; open(sys.argv[1], "w").write(str(os.getpid())); time.sleep(60)', pids),
            reaper,
            None,
            1.0,
        )

    assert wait_gone(pid_from(pids))


def test_without_a_process_listing_nothing_is_stopped_early(reaper):
    launch = quiet_wait.watching_launcher(0.3, interval_seconds=0.1, list_processes=lambda: None)

    with pytest.raises(subprocess.TimeoutExpired):
        launch(f"sleep 5 & wait # {reaper}", reaper, None, 1.0)


def test_an_interrupt_stops_the_runner_too(reaper):
    pids = reaper / "pid"
    interrupted: list[bool] = []

    def listing():
        if not interrupted and pids.exists() and pids.read_text().strip():
            interrupted.append(True)
            raise KeyboardInterrupt
        return quiet_wait.read_processes()

    launch = quiet_wait.watching_launcher(100.0, interval_seconds=0.1, list_processes=listing)
    with pytest.raises(KeyboardInterrupt):
        launch(f"echo $$ > {pids}; sleep 30 & wait", reaper, None, 60.0)

    assert wait_gone(pid_from(pids))


def test_the_interval_follows_the_limit():
    assert quiet_wait.interval_for(600) == 30
    assert quiet_wait.interval_for(40) == 10
    assert quiet_wait.interval_for(0.2) == pytest.approx(0.1)


# --- the runner dies with the supervisor ------------------------------------------------------------
#
# The runner runs in a session of its own, so a signal to the supervisor's process group no longer
# reaches it. Whatever ends the supervisor must still end the runner, as it did when the runner was
# in the supervisor's group: the supervisor's run lock covers only the supervisor's own life.

SUPERVISOR = """
import sys
from pathlib import Path
sys.path.insert(0, sys.argv[1])
from automation.supervisor import quiet_wait
launch = quiet_wait.watching_launcher(1000.0, interval_seconds=0.2)
launch("echo $$ > " + sys.argv[2] + "; i=0; while [ $i -lt 120 ]; do sleep 1; i=$((i+1)); done", Path.cwd(), None, 600.0)
"""


def guard_of(parent: int) -> bool:
    """Whether a guard process started by *parent* is running."""
    rows = quiet_wait.read_processes() or []
    return any(quiet_wait.GUARD_FLAG in proc.command and proc.ppid == parent and not proc.zombie for proc in rows)


@pytest.mark.parametrize("signum", [signal.SIGTERM, signal.SIGHUP, signal.SIGKILL], ids=["TERM", "HUP", "KILL"])
def test_a_signal_that_ends_the_supervisors_group_ends_the_runner(reaper, signum):
    pids = reaper / "runner-pid"
    # In a group of its own, so the signal can go to its whole group, as a terminal or a job runner sends it.
    supervisor = subprocess.Popen(
        [sys.executable, "-c", SUPERVISOR, str(REPO_ROOT), str(pids)], cwd=reaper, start_new_session=True
    )
    try:
        runner = pid_from(pids)
        if signum == signal.SIGKILL:  # nothing in the supervisor runs: its guard must see it go
            assert wait_for(lambda: guard_of(supervisor.pid)), "no guard watches the runner"
        os.killpg(supervisor.pid, signum)

        assert supervisor.wait(timeout=30) == -signum  # the supervisor ends as the signal ends it, as before
        assert wait_gone(runner, 20), f"the runner outlived a supervisor ended by {signal.Signals(signum).name}"
    finally:
        if supervisor.poll() is None:
            os.killpg(supervisor.pid, signal.SIGKILL)
            supervisor.wait()


main_thread_only = pytest.mark.skipif(
    threading.current_thread() is not threading.main_thread(), reason="signal handlers belong to the main thread"
)


@main_thread_only
def test_a_signal_stops_the_runner_and_then_reaches_the_supervisors_own_handler(reaper):
    pids = reaper / "pid"
    got: list[int] = []

    def handler(signum, frame):
        got.append(signum)

    previous = signal.signal(signal.SIGTERM, handler)
    try:
        launch = quiet_wait.watching_launcher(100.0, interval_seconds=0.1)
        with pytest.raises(quiet_wait.RunnerSignalled):
            launch(f"echo $$ > {pids}; kill -TERM {os.getpid()}; {BOUNDED_SLEEP_LOOP}", reaper, None, 30.0)

        assert got == [signal.SIGTERM]
        assert signal.getsignal(signal.SIGTERM) is handler
        assert wait_gone(pid_from(pids))
    finally:
        signal.signal(signal.SIGTERM, previous)


@main_thread_only
def test_the_supervisors_handlers_are_put_back_after_a_session(reaper):
    def handler(signum, frame):
        pass

    previous = {signum: signal.signal(signum, handler) for signum in (signal.SIGTERM, signal.SIGHUP)}
    try:
        assert quiet_wait.watching_launcher(5.0, interval_seconds=0.1)(f"exit 0 # {reaper}", reaper, None, 30.0) == 0
        assert signal.getsignal(signal.SIGTERM) is handler
        assert signal.getsignal(signal.SIGHUP) is handler
    finally:
        for signum, old in previous.items():
            signal.signal(signum, old)


@main_thread_only
def test_an_ignored_signal_stays_ignored(reaper):
    previous = signal.signal(signal.SIGHUP, signal.SIG_IGN)
    try:
        assert (
            quiet_wait.watching_launcher(5.0, interval_seconds=0.1)(f"kill -HUP {os.getpid()}; exit 6", reaper, None, 30.0) == 6
        )
        assert signal.getsignal(signal.SIGHUP) is signal.SIG_IGN
    finally:
        signal.signal(signal.SIGHUP, previous)


def test_a_session_that_exits_releases_its_guard(reaper):
    launch = quiet_wait.watching_launcher(5.0, interval_seconds=0.1)
    pids = reaper / "pid"

    assert launch(f"echo $$ > {pids}; sleep 1", reaper, None, 30.0) == 0

    pid_from(pids)
    assert wait_for(lambda: not guard_of(os.getpid()), 10), "the guard outlived the session"


def test_a_session_that_exits_keeps_what_it_left_running(reaper):
    # As before the flag: only a stop, a timeout or the supervisor's end stops what a session left.
    launch = quiet_wait.watching_launcher(5.0, interval_seconds=0.1)
    pids = reaper / "pid"

    assert launch(f"sh -c 'echo $$ > {pids}; sleep 30' & exit 0", reaper, None, 30.0) == 0

    left = pid_from(pids)
    time.sleep(1.5)  # the released guard has had time to act, if it wrongly would
    assert alive(left)


def test_a_zombie_left_in_the_session_doesnt_hold_the_stop():
    # A zombie can't be signalled away; it only waits to be reaped. The stop is done without it,
    # and a group whose only member is a zombie isn't signalled at all.
    sent: list[tuple[int, int]] = []
    root = 4242

    started = time.monotonic()
    done = quiet_wait.stop_session(
        root,
        list_processes=lambda: [Proc(root, 1, 0.0, "(sh)", pgid=root, zombie=True)],
        grace_seconds=3.0,
        poll_seconds=0.05,
        signal_group=lambda group, signum: sent.append((group, signum)),
    )

    assert time.monotonic() - started < 2.0
    assert done is True
    assert sent == []


def test_a_group_seen_empty_is_never_signalled_again():
    # The tool's group T empties, then an unrelated process gets T's number as pid and group: it
    # isn't the session's, so it gets nothing. The runner's group R never empties here.
    R, T = 5000, 5001
    listings = [
        [Proc(R, 1, 0.0, "sh -c agent", pgid=R), Proc(T, R, 0.0, "sh -c tool", pgid=T)],
        [Proc(R, 1, 0.0, "sh -c agent", pgid=R)],
        [Proc(R, 1, 0.0, "sh -c agent", pgid=R), Proc(T, 1, 0.0, "stranger", pgid=T)],
    ]
    looks: list[int] = []

    def listing() -> list[Proc]:
        looks.append(1)
        return listings[min(len(looks), len(listings)) - 1]

    sent: list[tuple[int, int]] = []
    done = quiet_wait.stop_session(
        R,
        list_processes=listing,
        grace_seconds=0.3,
        poll_seconds=0.05,
        signal_group=lambda group, signum: sent.append((group, signum)),
    )

    assert done is False  # R never went
    assert sent.count((T, signal.SIGTERM)) == 1
    assert (T, signal.SIGKILL) not in sent
    assert (R, signal.SIGTERM) in sent and (R, signal.SIGKILL) in sent


def test_a_stop_without_any_listing_is_not_confirmed():
    sent: list[tuple[int, int]] = []

    done = quiet_wait.stop_session(
        6000, list_processes=lambda: None, grace_seconds=0.2, poll_seconds=0.05, signal_group=lambda g, n: sent.append((g, n))
    )

    assert done is False
    assert (6000, signal.SIGTERM) in sent and (6000, signal.SIGKILL) in sent


@main_thread_only
def test_signals_held_during_a_stop_arrive_once_it_is_done():
    got: list[int] = []

    def handler(signum, frame):
        got.append(signum)

    previous = {signum: signal.signal(signum, handler) for signum in quiet_wait.HELD_SIGNALS}
    try:
        with quiet_wait.held_signals():
            os.kill(os.getpid(), signal.SIGTERM)
            os.kill(os.getpid(), signal.SIGINT)
            os.kill(os.getpid(), signal.SIGTERM)
            time.sleep(0.1)
            assert got == []
        assert got == [signal.SIGTERM, signal.SIGINT]
        assert all(signal.getsignal(signum) is handler for signum in quiet_wait.HELD_SIGNALS)
    finally:
        for signum, old in previous.items():
            signal.signal(signum, old)


@main_thread_only
def test_an_ignored_signal_stays_ignored_while_held():
    previous = signal.signal(signal.SIGHUP, signal.SIG_IGN)
    try:
        with quiet_wait.held_signals():
            os.kill(os.getpid(), signal.SIGHUP)
        assert signal.getsignal(signal.SIGHUP) is signal.SIG_IGN
    finally:
        signal.signal(signal.SIGHUP, previous)


def test_a_guard_given_up_on_stops_the_session(reaper):
    # The supervisor couldn't confirm the session gone: it closes the pipe without its word, and
    # the guard stops the session itself.
    pids = reaper / "pid"
    runner = subprocess.Popen(["sh", "-c", f"trap '' TERM; echo $$ > {pids}; {BOUNDED_SLEEP_LOOP}"], start_new_session=True)
    try:
        guard = quiet_wait._Guard.start()
        assert guard is not None
        guard.watch(runner.pid)
        pid_from(pids)
        guard.release(confirmed=False)

        assert runner.wait(timeout=30) == -signal.SIGKILL
    finally:
        if runner.poll() is None:
            os.killpg(runner.pid, signal.SIGKILL)
            runner.wait()


def test_a_guard_told_the_session_is_over_leaves_it(reaper):
    runner = subprocess.Popen(["sh", "-c", f"sleep 3 # {reaper}"], start_new_session=True)
    try:
        guard = quiet_wait._Guard.start()
        assert guard is not None
        guard.watch(runner.pid)
        guard.release(confirmed=True)

        assert runner.wait(timeout=30) == 0
    finally:
        if runner.poll() is None:
            os.killpg(runner.pid, signal.SIGKILL)
            runner.wait()


# A signal that arrives while a stop is under way must not cut it short: the runner below ignores
# SIGTERM, so only the stop's SIGKILL rounds end it.
STOPPING_SUPERVISOR = """
import sys
from pathlib import Path
sys.path.insert(0, sys.argv[1])
from automation.supervisor import quiet_wait
limit, marker, pids = float(sys.argv[2]), Path(sys.argv[3]), sys.argv[4]
stop = quiet_wait.stop_session
def marked(*args, **kwargs):
    marker.write_text("stopping")
    return stop(*args, **kwargs)
quiet_wait.stop_session = marked
release = quiet_wait._Guard.release
def recorded(self, *, confirmed):
    Path(str(marker) + ".released").write_text(str(confirmed))
    release(self, confirmed=confirmed)
quiet_wait._Guard.release = recorded
launch = quiet_wait.watching_launcher(limit, interval_seconds=0.25, grace_seconds=3.0)
launch("trap '' TERM; sleep 120 & echo $! > " + pids + "; wait", Path.cwd(), None, 600.0)
"""


@pytest.mark.parametrize(
    ("limit", "first", "second"),
    [(1.0, None, signal.SIGTERM), (1000.0, signal.SIGINT, signal.SIGINT)],
    ids=["TERM-during-a-stop-for-waiting", "Ctrl-C-twice"],
)
def test_a_signal_during_a_stop_doesnt_cut_it_short(reaper, limit, first, second):
    pids, marker = reaper / "sleep-pid", reaper / "stopping"
    supervisor = subprocess.Popen(
        [sys.executable, "-c", STOPPING_SUPERVISOR, str(REPO_ROOT), str(limit), str(marker), str(pids)],
        cwd=reaper,
        start_new_session=True,
    )
    try:
        sleeper = pid_from(pids)
        if first is not None:
            os.kill(supervisor.pid, first)
        assert wait_for(marker.exists), "the stop never began"
        time.sleep(0.5)  # well inside the stop's grace period
        os.kill(supervisor.pid, second)

        returncode = supervisor.wait(timeout=60)
        assert returncode != 0
        assert wait_gone(sleeper, 20), "a signal during the stop cut it short, and the runner outlived the supervisor"
        # The supervisor's own stop finished and saw the session gone: the guard wasn't what saved it.
        assert (reaper / "stopping.released").read_text() == "True"
    finally:
        if supervisor.poll() is None:
            os.killpg(supervisor.pid, signal.SIGKILL)
            supervisor.wait()


@main_thread_only
def test_a_stop_cut_into_by_a_signal_still_counts_as_confirmed(reaper, monkeypatch):
    # The signal is delivered once the stop is done; the stop's result must survive that.
    released: list[bool] = []
    release = quiet_wait._Guard.release

    def recorded(self, *, confirmed):
        released.append(confirmed)
        release(self, confirmed=confirmed)

    stop = quiet_wait.stop_session

    def signalled_stop(*args, **kwargs):
        os.kill(os.getpid(), signal.SIGTERM)
        return stop(*args, **kwargs)

    monkeypatch.setattr(quiet_wait._Guard, "release", recorded)
    monkeypatch.setattr(quiet_wait, "stop_session", signalled_stop)
    got: list[int] = []
    previous = signal.signal(signal.SIGTERM, lambda signum, frame: got.append(signum))
    try:
        launch = quiet_wait.watching_launcher(0.5, interval_seconds=0.1, grace_seconds=1.0)
        with pytest.raises(quiet_wait.RunnerSignalled):
            launch(f"trap '' TERM; echo {reaper} >/dev/null; {BOUNDED_SLEEP_LOOP}", reaper, None, 30.0)
    finally:
        signal.signal(signal.SIGTERM, previous)

    assert got == [signal.SIGTERM]
    assert released == [True]


def test_a_stop_that_cant_see_the_session_hands_it_to_the_guard(reaper, monkeypatch):
    released: list[bool] = []
    release = quiet_wait._Guard.release

    def recorded(self, *, confirmed):
        released.append(confirmed)
        release(self, confirmed=confirmed)

    monkeypatch.setattr(quiet_wait._Guard, "release", recorded)
    launch = quiet_wait.watching_launcher(100.0, interval_seconds=0.1, list_processes=lambda: None, grace_seconds=0.5)

    with pytest.raises(subprocess.TimeoutExpired):
        launch(f"sleep 30 # {reaper}", reaper, None, 0.5)

    assert released == [False]
