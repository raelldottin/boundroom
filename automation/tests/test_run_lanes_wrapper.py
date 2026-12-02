"""run_lanes with the real runner wrapper, as a consumer's queue names it (SPEC-014, found by RA-LANE-011).

The other run_lanes tests give the supervisor the scripted agent as its command, so the runner
wrapper, ``run_agent.sh``, never ran inside a lane. A lane is a linked worktree, whose ``.git`` is
a file, and the wrapper refused any repository root whose ``.git`` wasn't a directory: the first
real two-lane canary stopped both lanes with exit 66 before a runner started. Here the queue's
command is the wrapper, committed in the repository as the sync leaves it, and only the agent CLI
it launches is a double: the scripted agent behind a stand-in for ``claude``.
"""

from __future__ import annotations

import shlex
import shutil
import sys
from pathlib import Path

import pytest

from automation.tests.run_lanes_fixtures import (
    QUEUE,
    REPO_ROOT,
    git,
    isolate_environment,
    lane_root,
    make_repo,
    queue_document,
    run_lanes_over,
    slice_record,
)

WRAPPER = "automation/supervisor/run_agent.sh"
# The command a consumer's queue names, as automation/examples and the canary queue do.
TEMPLATE = (
    f"{WRAPPER} --repo-root {{repo_root}} --prompt-file {{prompt_file}} --context-file {{context_file}}"
    " --handoff-file {handoff_file} --slice-id {slice_id}"
)
A, B = "alpha", "beta"


@pytest.fixture
def state(tmp_path, monkeypatch) -> Path:
    path = tmp_path / "state"
    isolate_environment(monkeypatch, path)
    return path.resolve()


def test_two_lanes_run_through_the_runner_wrapper_and_both_land(tmp_path, state, monkeypatch):
    document = queue_document(
        [slice_record(A, 10, allowed_paths=["docs/a/"]), slice_record(B, 10, allowed_paths=["docs/b/"])],
        max_lanes=2,
        integration_validations=["true"],
        handoff_timeout_seconds=600,
        agent_command_template=TEMPLATE,
    )
    repo = make_repo(tmp_path / "case", document)
    wrapper = repo.root / WRAPPER
    wrapper.parent.mkdir(parents=True, exist_ok=True)
    shutil.copy2(REPO_ROOT / WRAPPER, wrapper)
    git(repo.root, "add", "-A")
    git(repo.root, "commit", "-q", "-m", "sync the runner wrapper")

    # The stand-in for the Claude Code CLI runs the scripted agent with what the wrapper exports to its runner.
    claude = repo.work / "claude"
    agent = [sys.executable, repo.work / "agent.py"]
    rest = [repo.work / "behaviours.json", repo.queue, repo.snapshots]
    claude.write_text(
        "#!/usr/bin/env bash\n"
        f'exec {shlex.join(map(str, agent))} "$BOUNDROOM_SUPERVISOR_HANDOFF_FILE" "$BOUNDROOM_SUPERVISOR_SLICE_ID" '
        f"{shlex.join(map(str, rest))}\n",
        encoding="utf-8",
    )
    claude.chmod(0o755)
    monkeypatch.setenv("BOUNDROOM_AGENT_RUNNER", "claude")
    monkeypatch.setenv("BOUNDROOM_CLAUDE_BIN", str(claude))

    # The queue's own command, not the scripted agent's: run_lanes_over passes --agent-cmd, so pass the template.
    monkeypatch.setattr(repo, "agent_command", lambda: TEMPLATE)
    outcome = run_lanes_over(repo, [], monkeypatch)

    assert outcome.exit_code == 0, outcome.stderr
    assert repo.statuses() == {A: "done", B: "done"}
    # Each runner ran in its own lane's worktree, which the run removed once the lane landed.
    cwds = {Path((repo.snapshots / f"{slice_id}.cwd").read_text(encoding="utf-8")) for slice_id in (A, B)}
    assert len(cwds) == 2 and all(cwd.parent == lane_root(state) for cwd in cwds), (cwds, lane_root(state))
    assert git(repo.root, "worktree", "list", "--porcelain").count("worktree ") == 1
    assert git(repo.root, "ls-files", "docs/a/alpha.md", "docs/b/beta.md").split() == ["docs/a/alpha.md", "docs/b/beta.md"]
    assert git(repo.root, "status", "--porcelain", "--", ".", f":!{QUEUE}") == ""
