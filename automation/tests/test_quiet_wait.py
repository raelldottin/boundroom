"""``quiet_wait``: a runner session that only waits for the machine to quiet down is stopped.

The pure parts (reading ``ps``, judging a process tree, the watch's clock) are tested on made-up
samples. The launcher is tested on real shell commands, with a short limit and interval.
"""

from __future__ import annotations

import os
import subprocess
import sys
import time
from pathlib import Path

import pytest

from automation.supervisor import quiet_wait
from automation.supervisor.quiet_wait import Proc, TreeSample

ROOT = 100


def procs(*rows: tuple[int, int, float, str]) -> list[Proc]:
    return [Proc(pid, ppid, cpu, command) for pid, ppid, cpu, command in rows]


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
    text = "  100     1   0:00.10 /bin/sh -c run agent\n  101   100   0:00.00 sleep 30\nnot a row\n\n  7 x 0:00 bad\n"

    assert quiet_wait.parse_ps(text) == procs((100, 1, 0.1, "/bin/sh -c run agent"), (101, 100, 0.0, "sleep 30"))


def test_an_unreadable_cpu_time_skips_the_row():
    assert quiet_wait.parse_ps("100 1 ??? sleep 3\n") == []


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


@pytest.mark.parametrize("command", ["python3 -m pytest -q", "sleepy-tool run", "make check", "git status", ""])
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
        (200, 1, 9.0, "sleep 999"),  # not the runner's
    )

    assert quiet_wait.sample_tree(rows, ROOT) == TreeSample(waiting_leaf=True, cpu_seconds=3.5)


def test_a_tree_with_no_waiting_leaf_is_not_waiting():
    rows = procs((ROOT, 1, 0.0, "sh -c agent"), (101, ROOT, 4.0, "python3 -m pytest -q"))

    assert quiet_wait.sample_tree(rows, ROOT) == TreeSample(waiting_leaf=False, cpu_seconds=4.0)


def test_a_sleep_with_children_is_not_a_leaf():
    rows = procs((ROOT, 1, 0.0, "sh"), (101, ROOT, 0.0, "sleep 5"), (102, 101, 0.0, "python3 -m pytest"))

    assert quiet_wait.sample_tree(rows, ROOT) == TreeSample(waiting_leaf=False, cpu_seconds=0.0)


# --- /proc ------------------------------------------------------------------------------------------


def fake_proc(root: Path, pid: int, stat: str, cmdline: bytes) -> None:
    (root / str(pid)).mkdir()
    (root / str(pid) / "stat").write_text(stat)
    (root / str(pid) / "cmdline").write_bytes(cmdline)


def stat_line(pid: int, comm: str, ppid: int, utime: int, stime: int) -> str:
    # Fields 3 to 15 of proc_pid_stat(5): state, ppid, pgrp, session, tty_nr, tpgid, flags, minflt,
    # cminflt, majflt, cmajflt, utime, stime; then more that the reader ignores.
    return f"{pid} ({comm}) S {ppid} 1 1 0 -1 0 0 0 0 0 {utime} {stime} 0 0 20 0 1 0 100 0 0\n"


def test_proc_rows_are_read_with_tick_resolution(tmp_path):
    fake_proc(tmp_path, 10, stat_line(10, "bash", 1, 150, 50), b"bash\0-c\0sleep 30; true\0")
    # A comm may hold spaces and parentheses; the fields start after the last ')'.
    fake_proc(tmp_path, 11, stat_line(11, "a b) (c", 10, 3, 0), b"")
    (tmp_path / "self").mkdir()
    (tmp_path / "12").mkdir()  # a process that exited between the listing and the read

    rows = sorted(quiet_wait.read_proc(tmp_path, ticks_per_second=100), key=lambda proc: proc.pid)

    assert rows == [
        Proc(10, 1, 2.0, "bash -c sleep 30; true"),
        Proc(11, 10, pytest.approx(0.03), "(a b) (c)"),
    ]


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


def test_cpu_from_exited_processes_vanishing_isnt_negative_work():
    watch = quiet_wait.Watch(limit_seconds=10)
    watch.observe(waiting(cpu=5.0), 0.0)

    assert watch.observe(waiting(cpu=0.0), 10.0)


# --- the launcher, on real processes ----------------------------------------------------------------


def alive(pid: int) -> bool:
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    return True


def wait_gone(pid: int, seconds: float = 5.0) -> bool:
    deadline = time.monotonic() + seconds
    while time.monotonic() < deadline:
        if not alive(pid):
            return True
        time.sleep(0.05)
    return False


def pid_from(path: Path, seconds: float = 5.0) -> int:
    deadline = time.monotonic() + seconds
    while time.monotonic() < deadline:
        if path.exists() and path.read_text().strip():
            return int(path.read_text())
        time.sleep(0.02)
    raise AssertionError(f"{path} never written")


def test_a_runner_that_only_waits_is_stopped_with_its_process_group(tmp_path):
    launch = quiet_wait.watching_launcher(1.0, interval_seconds=0.1)
    pids = tmp_path / "pid"
    command = f"sh -c 'echo $$ > {pids}; while :; do sleep 1; done' & wait"

    started = time.monotonic()
    with pytest.raises(quiet_wait.RunnerWaiting) as raised:
        launch(command, tmp_path, None, 60.0)

    assert time.monotonic() - started < 10
    assert raised.value.waited_seconds >= 1.0
    assert raised.value.elapsed_seconds >= raised.value.waited_seconds
    assert wait_gone(pid_from(pids))  # the loop, a grandchild, is gone too


def test_a_working_runner_is_left_alone(tmp_path):
    launch = quiet_wait.watching_launcher(0.5, interval_seconds=0.1)
    busy = f"{sys.executable} -c 'import time\nend = time.time() + 2\nwhile time.time() < end: pass'"

    assert launch(f"sleep 30 & {busy}; kill $!; exit 3", tmp_path, None, 60.0) == 3


def test_the_launcher_holds_a_coarse_cpu_clock_to_its_resolution(tmp_path):
    # A listing that shows no CPU at all, as procps ps does for under a second's work, can't stop
    # a session sooner than BUSY_SHARE of a core would show at that resolution (20 s at 1 s).
    def no_cpu() -> list[Proc]:
        rows = quiet_wait.read_processes()
        assert rows is not None
        return [Proc(proc.pid, proc.ppid, 0.0, proc.command) for proc in rows]

    launch = quiet_wait.watching_launcher(0.3, interval_seconds=0.05, list_processes=no_cpu, resolution_seconds=1.0)

    assert launch("sleep 2; exit 4", tmp_path, None, 60.0) == 4


def test_a_runner_that_exits_returns_its_exit_code(tmp_path):
    launch = quiet_wait.watching_launcher(5.0, interval_seconds=0.1)

    assert launch("exit 7", tmp_path, None, 60.0) == 7


def test_the_environment_and_directory_are_the_runners(tmp_path):
    launch = quiet_wait.watching_launcher(5.0, interval_seconds=0.1)

    assert (
        launch(
            'test "$(pwd -P)" = "$EXPECTED" && test "$MARK" = yes',
            tmp_path,
            {"EXPECTED": str(tmp_path.resolve()), "MARK": "yes", "PATH": os.environ["PATH"]},
            60.0,
        )
        == 0
    )


def test_the_timeout_still_applies_and_stops_the_group(tmp_path):
    launch = quiet_wait.watching_launcher(100.0, interval_seconds=0.1)
    pids = tmp_path / "pid"

    with pytest.raises(subprocess.TimeoutExpired):
        launch(
            f'{sys.executable} -c \'import os, time; open("{pids}", "w").write(str(os.getpid())); time.sleep(60)\'',
            tmp_path,
            None,
            1.0,
        )

    assert wait_gone(pid_from(pids))


def test_without_a_process_listing_nothing_is_stopped_early(tmp_path):
    launch = quiet_wait.watching_launcher(0.3, interval_seconds=0.1, list_processes=lambda: None)

    with pytest.raises(subprocess.TimeoutExpired):
        launch("sleep 5 & wait", tmp_path, None, 1.0)


def test_an_interrupt_stops_the_runner_too(tmp_path):
    pids = tmp_path / "pid"

    def listing():
        if pids.exists() and pids.read_text().strip():
            raise KeyboardInterrupt
        return []

    launch = quiet_wait.watching_launcher(100.0, interval_seconds=0.1, list_processes=listing)
    with pytest.raises(KeyboardInterrupt):
        launch(f"echo $$ > {pids}; sleep 30 & wait", tmp_path, None, 60.0)

    assert wait_gone(pid_from(pids))


def test_the_interval_follows_the_limit():
    assert quiet_wait.interval_for(600) == 30
    assert quiet_wait.interval_for(40) == 10
    assert quiet_wait.interval_for(0.2) == pytest.approx(0.1)
