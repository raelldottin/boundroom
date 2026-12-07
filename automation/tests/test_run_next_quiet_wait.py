"""``run_next --quiet-wait-limit``: a runner that only waits for a quiet machine is stopped and started once more.

A scripted agent waits (a ``sleep`` loop) or works, as its spec file says for each of its runs.
The waiting it does is what a runner on a loaded machine does instead of running its validations.
"""

from __future__ import annotations

import json
import shlex
import sys

import pytest

from automation.supervisor import quiet_wait, run_next
from automation.supervisor import run_lanes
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
# "wait" loops on sleep until stopped, anything else writes a done handoff.
AGENT = r"""
import json, subprocess, sys, time
from pathlib import Path
handoff, slice_id, prompt, spec, log = sys.argv[1:6]
runs = Path(log).read_text().splitlines() if Path(log).exists() else []
with open(log, "a") as handle:
    handle.write(slice_id + "\n")
Path(log + f".prompt{len(runs) + 1}").write_text(Path(prompt).read_text())
plan = json.loads(Path(spec).read_text())
if plan[min(len(runs), len(plan) - 1)] == "wait":
    subprocess.run(["sh", "-c", "while :; do uptime >/dev/null; sleep 1; done"])
    sys.exit("the scripted agent was not stopped")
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
"""


@pytest.fixture
def repo(tmp_path, monkeypatch) -> Repo:
    isolate_environment(monkeypatch, tmp_path / "state")
    made = make_repo(tmp_path, queue_document([slice_record(SLICE, 10)], handoff_timeout_seconds=60))
    (made.work / "wait-agent.py").write_text(AGENT, encoding="utf-8")
    return made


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


def test_a_runner_that_waits_again_fails_the_slice(repo, monkeypatch):
    plan(repo, "wait", "wait")

    outcome = run_next_over(repo, flags(repo, "--quiet-wait-limit", LIMIT), monkeypatch)

    assert runs(repo) == 2
    assert [report["decision"] for report in outcome.reports] == ["stop_failed"]
    reason = outcome.reports[0]["reason"]
    assert "only waited for the machine to quiet down" in reason and "started once more" in reason
    assert repo.statuses() == {SLICE: "failed"}


def test_without_the_limit_a_working_runner_runs_once(repo, monkeypatch):
    plan(repo, "work")

    outcome = run_next_over(repo, flags(repo), monkeypatch)

    assert outcome.exit_code == 0, outcome.stderr
    assert runs(repo) == 1
    assert quiet_wait.RESTART_NOTE not in prompt_of(repo, 1)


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
