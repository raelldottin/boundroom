"""``run_next --quiet-wait-limit``: a runner that only waits for a quiet machine is stopped and started once more.

A scripted agent waits (a ``sleep`` loop) or works, as its spec file says for each of its runs.
The waiting it does is what a runner on a loaded machine does instead of running its validations.
"""

from __future__ import annotations

import json
import shlex
import subprocess
import sys
from pathlib import Path

import pytest

from automation.supervisor import quiet_wait, run_next
from automation.supervisor import run_lanes
from automation.tests.process_cleanup import kill_processes_naming
from automation.tests.run_lanes_fixtures import (
    Repo,
    isolate_environment,
    make_repo,
    queue_document,
    run_lanes_over,
    run_next_over,
    slice_record,
)

SLICE = "fix-docs"
LIMIT = "1"

# Each run logs itself and its prompt, then does what the spec says for that run (by count):
# "wait" loops on sleep until stopped (for two minutes at most), "exit" exits 0 and does nothing,
# "work-then-wait" commits, writes a done handoff and then waits, and anything else commits and
# writes a done handoff.
AGENT = r"""
import json, subprocess, sys, time
from pathlib import Path
handoff, slice_id, prompt, spec, log = sys.argv[1:6]
runs = Path(log).read_text().splitlines() if Path(log).exists() else []
with open(log, "a") as handle:
    handle.write(slice_id + "\n")
Path(log + f".prompt{len(runs) + 1}").write_text(Path(prompt).read_text())
plan = json.loads(Path(spec).read_text())
step = plan[min(len(runs), len(plan) - 1)]
def wait():
    subprocess.run(["sh", "-c", "i=0; while [ $i -lt 120 ]; do uptime >/dev/null; sleep 1; i=$((i+1)); done"])
    sys.exit("the scripted agent was not stopped")
if step == "wait":
    wait()
if step == "exit":
    sys.exit(0)
Path("docs").mkdir(exist_ok=True)
Path(f"docs/{slice_id}.md").write_text("done\n")
subprocess.run(["git", "add", "--", f"docs/{slice_id}.md"], check=True)
subprocess.run(["git", "commit", "-q", "-m", slice_id], check=True)
Path(handoff).parent.mkdir(parents=True, exist_ok=True)
Path(handoff).write_text(json.dumps({
    "slice_id": slice_id, "status": "done", "summary": "Scripted.", "files_touched": [f"docs/{slice_id}.md"],
    "validations_passed": [], "validations_failed": [], "proof_level": "doc-only",
    "missing_proof_levels": [], "contract_status_changes": [], "residual_risks": ["None known."],
    "recommended_next_slice": "", "recommended_next_reason": "", "repo_clean_status": "clean",
    "git_mirror_status": "not-checked", "dirty_paths_outside_scope": [], "timestamp": "2026-11-27T00:00:00Z"}))
if step == "work-then-wait":
    wait()
"""


@pytest.fixture
def repo(tmp_path, monkeypatch):
    isolate_environment(monkeypatch, tmp_path / "state")
    made = make_repo(tmp_path, queue_document([slice_record(SLICE, 10)], handoff_timeout_seconds=60))
    (made.work / "wait-agent.py").write_text(AGENT, encoding="utf-8")
    # Whatever happens in the test, no scripted agent outlives it.
    yield made
    kill_processes_naming(tmp_path)


def plan(repo: Repo, *runs: str) -> None:
    (repo.work / "spec.json").write_text(json.dumps(list(runs)), encoding="utf-8")


def flags(repo: Repo, *extra: str) -> list[str]:
    command = " ".join(
        [
            shlex.quote(sys.executable),
            shlex.quote(str(repo.work / "wait-agent.py")),
            "{handoff_file}",
            "{slice_id}",
            "{prompt_file}",
        ]
        + [shlex.quote(str(repo.work / name)) for name in ("spec.json", "runs.log")]
    )
    return ["--agent-cmd", command, "--single-slice", *extra]


def runs(repo: Repo) -> int:
    log = repo.work / "runs.log"
    return len(log.read_text(encoding="utf-8").split()) if log.exists() else 0


def prompt_of(repo: Repo, run: int) -> str:
    return (repo.work / f"runs.log.prompt{run}").read_text(encoding="utf-8")


def runner_of(outcome) -> dict:
    return outcome.reports[0]["slice_run"]["runner"]


def test_a_runner_that_only_waits_is_started_once_more_with_a_note(repo, monkeypatch):
    plan(repo, "wait", "work")

    outcome = run_next_over(repo, flags(repo, "--quiet-wait-limit", LIMIT), monkeypatch)

    assert outcome.exit_code == 0, outcome.stderr
    assert runs(repo) == 2
    assert "only waited for the machine to quiet down" in outcome.stderr
    assert quiet_wait.RESTART_NOTE not in prompt_of(repo, 1)
    assert quiet_wait.RESTART_NOTE in prompt_of(repo, 2)
    assert [report["decision"] for report in outcome.reports] != ["stop_failed"]
    assert repo.statuses() == {SLICE: "done"}
    runner = runner_of(outcome)
    assert runner["restarts"] == 1
    [stopped] = runner["stopped_sessions"]
    assert stopped["restarted"] is True
    assert stopped["waited_seconds"] >= float(LIMIT)
    assert stopped["seconds"] >= stopped["waited_seconds"]
    assert (stopped["cost_usd"], stopped["turns"]) == (None, None)  # the scripted agent reports none
    assert runner["seconds"] > stopped["seconds"]  # the record's own length covers both sessions


def test_a_runner_that_waits_again_fails_the_slice(repo, monkeypatch):
    plan(repo, "wait", "wait")

    outcome = run_next_over(repo, flags(repo, "--quiet-wait-limit", LIMIT), monkeypatch)

    assert outcome.exit_code == 2
    assert runs(repo) == 2
    assert [report["decision"] for report in outcome.reports] == ["stop_failed"]
    reason = outcome.reports[0]["reason"]
    assert "only waited for the machine to quiet down" in reason and "started once more" in reason
    assert repo.statuses() == {SLICE: "failed"}
    runner = runner_of(outcome)
    assert runner["restarts"] == 1
    assert [stopped["restarted"] for stopped in runner["stopped_sessions"]] == [True, False]


def test_the_stopped_sessions_handoff_is_moved_aside_and_never_accepted(repo, monkeypatch):
    # The first session commits and writes a done handoff, then only waits. The second exits
    # without a handoff of its own: the slice must not pass on the stopped session's word.
    plan(repo, "work-then-wait", "exit")

    outcome = run_next_over(repo, flags(repo, "--quiet-wait-limit", LIMIT), monkeypatch)

    assert runs(repo) == 2
    assert [report["decision"] for report in outcome.reports] == ["stop_failed"]
    assert "Missing handoff artifact" in outcome.reports[0]["reason"]
    assert repo.statuses() == {SLICE: "failed"}
    aside = list((repo.root / "automation" / "handoffs").glob(f"*-{SLICE}.json.stopped"))
    assert len(aside) == 1 and json.loads(aside[0].read_text())["status"] == "done"
    assert "moved it aside" in prompt_of(repo, 2)
    assert "moved aside" in outcome.stderr


def test_without_the_limit_a_working_runner_runs_once(repo, monkeypatch):
    plan(repo, "work")

    outcome = run_next_over(repo, flags(repo), monkeypatch)

    assert outcome.exit_code == 0, outcome.stderr
    assert runs(repo) == 1
    assert quiet_wait.RESTART_NOTE not in prompt_of(repo, 1)
    runner = runner_of(outcome)
    assert (runner["restarts"], runner["stopped_sessions"]) == (0, [])


@pytest.mark.parametrize("value", ["0", "-5"])
def test_a_limit_that_isnt_above_zero_is_refused(repo, monkeypatch, value):
    plan(repo, "work")

    outcome = run_next_over(repo, flags(repo, "--quiet-wait-limit", value), monkeypatch)

    assert outcome.exit_code == run_next.EX_USAGE
    assert "--quiet-wait-limit" in outcome.stderr
    assert runs(repo) == 0


def test_run_lanes_refuses_the_limit_rather_than_ignoring_it(repo, monkeypatch):
    plan(repo, "work")

    outcome = run_lanes_over(repo, flags(repo, "--quiet-wait-limit", LIMIT), monkeypatch)

    assert outcome.exit_code == run_lanes.EX_USAGE
    assert "--quiet-wait-limit works with run_next only" in outcome.stderr
    assert runs(repo) == 0


# --- the restart itself, step by step (agent_steps) ---------------------------------------------------


class Steps:
    """``agent_steps`` for one slice, driven by hand: the launcher's part is played by the test."""

    def __init__(self, tmp_path: Path, timeout: float = 60.0) -> None:
        self.handoff = tmp_path / "handoffs" / "20261207T000000Z-s.json"
        self.reported: list[run_next.RunnerResult] = []
        self.stopped: list[dict] = []
        self.steps = run_next.agent_steps(
            repo_root=tmp_path,
            queue_data={"policy": {"handoff_timeout_seconds": timeout}},
            slice_record={"slice_id": "s"},
            prompt_text="Do the slice.",
            context_bundle={},
            handoff_path=self.handoff,
            command_template="run {prompt_file}",
            on_result=self.reported.append,
            on_stopped=self.stopped.append,
        )
        self.first = next(self.steps)

    def result_file(self, launch: run_next.Launch) -> Path:
        assert launch.env is not None
        return Path(launch.env[run_next.RUNNER_RESULT_ENV])

    def prompt(self, launch: run_next.Launch) -> str:
        return Path(shlex.split(launch.command)[1]).read_text(encoding="utf-8")


def test_the_restarted_session_gets_only_the_time_that_is_left(tmp_path):
    steps = Steps(tmp_path, timeout=60.0)
    assert steps.first.timeout_seconds == 60.0

    second = steps.steps.throw(quiet_wait.RunnerWaiting(5.0, 40.0))

    assert second.timeout_seconds == pytest.approx(20.0)
    assert second.command == steps.first.command
    assert quiet_wait.RESTART_NOTE not in "Do the slice."
    assert quiet_wait.RESTART_NOTE in steps.prompt(second)


@pytest.mark.parametrize("elapsed", [60.0, 75.0])
def test_a_session_stopped_at_or_past_the_timeout_is_not_started_again(tmp_path, elapsed):
    steps = Steps(tmp_path, timeout=60.0)

    with pytest.raises(subprocess.TimeoutExpired):
        steps.steps.throw(quiet_wait.RunnerWaiting(5.0, elapsed))

    assert [entry["restarted"] for entry in steps.stopped] == [False]


def test_the_stopped_sessions_result_is_its_own_and_never_the_restarted_ones(tmp_path):
    steps = Steps(tmp_path)
    steps.result_file(steps.first).write_text(
        json.dumps({"total_cost_usd": 1.25, "num_turns": 7, "subtype": "success", "result": "first"}), encoding="utf-8"
    )

    second = steps.steps.throw(quiet_wait.RunnerWaiting(5.0, 10.0))
    assert steps.result_file(second).read_text(encoding="utf-8") == ""
    with pytest.raises(StopIteration) as finished:
        steps.steps.send(0)  # the second session wrote no result

    assert finished.value.value == 0
    assert [(result.cost_usd, result.turns) for result in steps.reported] == [(None, None)]
    assert steps.stopped == [
        {
            "seconds": 10.0,
            "waited_seconds": 5.0,
            "restarted": True,
            "cost_usd": 1.25,
            "turns": 7,
            "result_subtype": "success",
        }
    ]


def test_the_stopped_sessions_handoff_is_moved_aside_before_the_restart(tmp_path):
    steps = Steps(tmp_path)
    steps.handoff.parent.mkdir(parents=True)
    steps.handoff.write_text('{"status": "done"}', encoding="utf-8")

    steps.steps.throw(quiet_wait.RunnerWaiting(5.0, 10.0))

    assert not steps.handoff.exists()
    assert steps.handoff.with_name(steps.handoff.name + ".stopped").read_text(encoding="utf-8") == '{"status": "done"}'


def test_with_no_handoff_nothing_is_moved(tmp_path):
    steps = Steps(tmp_path)

    steps.steps.throw(quiet_wait.RunnerWaiting(5.0, 10.0))

    assert not steps.handoff.with_name(steps.handoff.name + ".stopped").exists()


def test_a_second_wait_is_the_slices_failure(tmp_path):
    steps = Steps(tmp_path)
    steps.steps.throw(quiet_wait.RunnerWaiting(5.0, 10.0))

    with pytest.raises(quiet_wait.RunnerWaitedAgain):
        steps.steps.throw(quiet_wait.RunnerWaiting(6.0, 20.0))

    assert [(entry["waited_seconds"], entry["restarted"]) for entry in steps.stopped] == [(5.0, True), (6.0, False)]


def test_the_quiet_wait_launcher_wont_replace_a_workspaces_own(tmp_path):
    def own(command, cwd, env, timeout_seconds):
        return 0

    class OwnLauncher(run_next.Workspace):
        launch = staticmethod(own)

    assert run_next.launcher_for(None, OwnLauncher(tmp_path)) is own
    assert run_next.launcher_for(None, run_next.Workspace(tmp_path)) is run_next.launch_in_place
    assert run_next.launcher_for(5.0, run_next.Workspace(tmp_path)) is not run_next.launch_in_place
    with pytest.raises(ValueError, match="--quiet-wait-limit"):
        run_next.launcher_for(5.0, OwnLauncher(tmp_path))
