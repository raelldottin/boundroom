"""Checkpoints and supervisor-run commands in lanes (owner decision 3 on #323).

- Before anything that didn't land can be lost, its commits are kept at
  ``refs/boundroom/checkpoints/<run_id>/<slice_id>``, named in its attempt record (``checkpoint``) and in the
  decision report: a lane that failed or was blocked, a child lane that didn't land, an interrupted lane, and an
  attempt reconcile didn't mark done. A lane that landed, or made no commit, gets none.
- The no-push guard is for runner sessions only: the supervisor's validation replay and the queue's
  ``integration_validations`` run without it, so a validation that pushes passes there.

Real Git, a real queue and lane root; the scripted agent is the only stand-in.
"""

from __future__ import annotations

import json
import os
import subprocess
from pathlib import Path

import pytest

from automation.supervisor import lane_recovery, policy
from automation.tests.run_lanes_fixtures import (
    Crash,
    Repo,
    git,
    isolate_environment,
    lane_root,
    make_repo,
    queue_document,
    run_lanes_over,
    slice_record,
)

A, B, P = "a-slice", "b-slice", "parent"
CHECKPOINTS = "refs/boundroom/checkpoints/"


@pytest.fixture
def state(tmp_path, monkeypatch) -> Path:
    path = tmp_path / "state"
    isolate_environment(monkeypatch, path)
    return path.resolve()


def repo_with(tmp_path: Path, *slices: dict, behaviours: dict, extra_files=None, **policy_fields) -> Repo:
    policy_fields.setdefault("handoff_timeout_seconds", 600)
    repo = make_repo(tmp_path / "case", queue_document(list(slices), **policy_fields), extra_files=extra_files)
    repo.behave(behaviours)
    return repo


def records(state: Path) -> dict[str, lane_recovery.AttemptRecord]:
    loaded = lane_recovery.read_records(lane_root(state))
    assert all(isinstance(item, lane_recovery.AttemptRecord) for item in loaded), loaded
    return {(item.child_id or item.slice_id): item for item in loaded if isinstance(item, lane_recovery.AttemptRecord)}


def checkpoint_refs(repo: Repo) -> dict[str, str]:
    listed = git(repo.root, "for-each-ref", "--format=%(refname) %(objectname)", CHECKPOINTS)
    return dict(line.split(" ") for line in listed.splitlines())


def bare(tmp_path: Path, name: str) -> Path:
    path = tmp_path / name
    subprocess.run(["git", "init", "-q", "--bare", str(path)], check=True)
    return path


# --- checkpoints -------------------------------------------------------------------------------------


@pytest.mark.parametrize("behaviour", ["failed", "blocked", "outside"])
def test_a_lane_that_does_not_land_keeps_its_commits_at_its_checkpoint(tmp_path, state, monkeypatch, behaviour):
    repo = repo_with(tmp_path, slice_record(A, 10, allowed_paths=["docs/a/"], max_files_changed=2), behaviours={A: behaviour})
    base = repo.head()
    outcome = run_lanes_over(repo, [], monkeypatch)

    assert repo.statuses()[A] in ("failed", "blocked"), outcome.stderr
    record = records(state)[A]
    head = git(record.worktree, "rev-parse", "HEAD")
    expected = {"ref": f"{CHECKPOINTS}{record.run_id}/{A}", "commit": head}
    assert head != base
    (report,) = outcome.reports
    assert report["lane"]["checkpoint"] == expected
    assert record.checkpoint is not None and record.checkpoint.to_json() == expected
    assert checkpoint_refs(repo) == {expected["ref"]: head}
    assert repo.head() == base  # nothing landed

    # A person removes the kept worktree and its branch, as the refusal says: the commits stay reachable.
    git(repo.root, "worktree", "remove", "--force", str(record.worktree))
    git(repo.root, "branch", "-D", record.branch)
    assert git(repo.root, "rev-parse", f"{expected['ref']}^{{commit}}") == head
    assert git(repo.root, "log", "-1", "--format=%s", expected["ref"]) == A


def test_a_lane_that_fails_under_the_supervisor_keeps_its_commits_at_its_checkpoint(tmp_path, state, monkeypatch):
    # Someone commits to the branch while the lane runs, so its integration is refused: supervisor_error.
    repo = repo_with(tmp_path, slice_record(A, 10, allowed_paths=["docs/a/"]), behaviours={A: "conflict-main"})
    outcome = run_lanes_over(repo, [], monkeypatch)

    (report,) = outcome.reports
    assert outcome.exit_code == 2 and repo.statuses() == {A: "failed"}, outcome.stderr
    record = records(state)[A]
    head = git(record.worktree, "rev-parse", "HEAD")
    expected = {"ref": f"{CHECKPOINTS}{record.run_id}/{A}", "commit": head}
    assert report["lane"]["checkpoint"] == expected
    assert record.checkpoint is not None and record.checkpoint.to_json() == expected
    assert checkpoint_refs(repo) == {expected["ref"]: head}


def test_a_lane_that_lands_or_makes_no_commit_has_no_checkpoint(tmp_path, state, monkeypatch):
    repo = repo_with(
        tmp_path,
        slice_record(A, 10, allowed_paths=["docs/a/"]),
        slice_record(B, 20, allowed_paths=["docs/b/"]),
        behaviours={B: "exit:3"},
    )
    outcome = run_lanes_over(repo, [], monkeypatch)

    assert repo.statuses() == {A: "done", B: "failed"}
    assert [report["lane"]["checkpoint"] for report in outcome.reports] == [None, None]
    assert checkpoint_refs(repo) == {}
    assert all(record.checkpoint is None for record in records(state).values())


def test_a_child_lane_that_does_not_land_has_a_checkpoint_of_its_own(tmp_path, state, monkeypatch):
    plan = {
        "children": [
            {
                "child_id": "lexer",
                "objective": "Do the part.",
                "allowed_paths": ["src/lexer/"],
                "depends_on": [],
                "max_files_changed": 1,
                "required_validations": [],
            }
        ]
    }
    record = slice_record(P, 10, allowed_paths=["src/"], max_files_changed=4)
    record["delegation"] = {"max_children": 2, "max_lanes": 1, "child_timeout_seconds": 600}
    repo = repo_with(
        tmp_path, record, behaviours={P: {"lane_plan": plan}, f"{P}.lexer": "failed"}, integration_validations=["true"]
    )
    repo.delegation = True
    outcome = run_lanes_over(repo, [], monkeypatch)

    assert repo.statuses() == {P: "failed"}
    found = records(state)
    child = found["lexer"]
    head = git(child.worktree, "rev-parse", "HEAD")
    expected = {"ref": f"{CHECKPOINTS}{child.run_id}/{P}.lexer", "commit": head}
    (report,) = outcome.reports
    (verdict,) = report["delegation"]["children"]
    assert verdict["checkpoint"] == expected
    assert child.checkpoint is not None and child.checkpoint.to_json() == expected
    # The parent made no commit of its own, and its child didn't land on its branch: nothing of its to keep.
    assert report["lane"]["checkpoint"] is None and found[P].checkpoint is None
    assert checkpoint_refs(repo) == {expected["ref"]: head}


def test_an_interrupted_lane_keeps_its_commits_at_its_checkpoint(tmp_path, state, monkeypatch):
    repo = repo_with(tmp_path, slice_record(A, 10), behaviours={A: f"commit-signal:{os.getpid()}"})
    outcome = run_lanes_over(repo, [], monkeypatch)

    assert outcome.exit_code == 143 and repo.statuses() == {A: "failed"}
    record = records(state)[A]
    head = git(record.worktree, "rev-parse", "HEAD")
    assert record.checkpoint is not None and record.checkpoint.to_json() == {
        "ref": f"{CHECKPOINTS}{record.run_id}/{A}",
        "commit": head,
    }
    assert checkpoint_refs(repo) == {record.checkpoint.ref: head}


def test_reconcile_keeps_the_commits_of_a_lane_it_fails(tmp_path, state, monkeypatch):
    repo = repo_with(tmp_path, slice_record(A, 10), behaviours={})

    def crash(*args, **kwargs):
        raise Crash("before the verdict")

    with monkeypatch.context() as crashing:
        crashing.setattr(policy, "evaluate_completion", crash)
        with pytest.raises(Crash):
            run_lanes_over(repo, [], monkeypatch)
    assert checkpoint_refs(repo) == {}

    reconciled = run_lanes_over(repo, ["--reconcile"], monkeypatch)
    report = json.loads(reconciled.stdout)
    record = records(state)[A]
    head = git(record.worktree, "rev-parse", "HEAD")
    expected = {"ref": f"{CHECKPOINTS}{record.run_id}/{A}", "commit": head}
    assert report["checkpoints"] == [{"slice_id": A, **expected}]
    assert record.checkpoint is not None and record.checkpoint.to_json() == expected
    assert checkpoint_refs(repo) == {expected["ref"]: head}
    assert repo.statuses() == {A: "failed"}


def test_reconcile_keeps_the_commits_of_a_child_lane_whose_parent_it_fails(tmp_path, state, monkeypatch):
    plan = {
        "children": [
            {
                "child_id": "lexer",
                "objective": "Do the part.",
                "allowed_paths": ["src/lexer/"],
                "depends_on": [],
                "max_files_changed": 1,
                "required_validations": [],
            }
        ]
    }
    record = slice_record(P, 10, allowed_paths=["src/"], max_files_changed=4)
    record["delegation"] = {"max_children": 2, "max_lanes": 1, "child_timeout_seconds": 600}
    repo = repo_with(tmp_path, record, behaviours={P: {"lane_plan": plan}}, integration_validations=["true"])
    repo.delegation = True

    def crash(*args, **kwargs):  # the child committed; the run dies as the supervisor judges it
        raise Crash("before the child's verdict")

    with monkeypatch.context() as crashing:
        crashing.setattr(policy, "evaluate_completion", crash)
        with pytest.raises(Crash):
            run_lanes_over(repo, [], monkeypatch)

    reconciled = run_lanes_over(repo, ["--reconcile"], monkeypatch)
    child = records(state)["lexer"]
    head = git(child.worktree, "rev-parse", "HEAD")
    expected = {"ref": f"{CHECKPOINTS}{child.run_id}/{P}.lexer", "commit": head}
    assert {"slice_id": f"{P}.lexer", **expected} in json.loads(reconciled.stdout)["checkpoints"]
    assert child.checkpoint is not None and child.checkpoint.to_json() == expected
    assert checkpoint_refs(repo)[expected["ref"]] == head


def test_a_checkpoint_never_moves_an_existing_ref_or_follows_a_symbolic_one(tmp_path, state, monkeypatch):
    # A runner plants a symbolic ref at its checkpoint's name, pointing at the branch: the supervisor refuses it.
    run_id_file = tmp_path / "run-id"
    repo = repo_with(tmp_path, slice_record(A, 10, allowed_paths=["docs/a/"]), behaviours={A: "failed"})
    real = lane_recovery.make_checkpoint

    def planted(repo_root, record, slice_id, environ):
        run_id_file.write_text(record.run_id)
        git(repo_root, "symbolic-ref", lane_recovery.checkpoint_ref(record.run_id, slice_id), "refs/heads/main")
        return real(repo_root, record, slice_id, environ)

    monkeypatch.setattr(lane_recovery, "make_checkpoint", planted)
    base = repo.head()
    outcome = run_lanes_over(repo, [], monkeypatch)

    assert repo.head() == base  # main didn't move
    assert "couldn't keep slice a-slice's commits at a checkpoint" in outcome.stderr
    assert outcome.reports[0]["lane"]["checkpoint"] is None


# --- supervisor-run commands run without the runner's no-push guard ----------------------------------


def test_the_validation_replay_and_integration_validations_may_push(tmp_path, state, monkeypatch):
    replayed, integrated = bare(tmp_path, "replayed.git"), bare(tmp_path, "integrated.git")
    makefile = f"architecture:\n\tgit push -q {replayed} HEAD:refs/heads/replayed-$$$$\n"
    repo = repo_with(
        tmp_path,
        slice_record(A, 10, allowed_paths=["docs/a/"], required_validations=["make architecture"]),
        slice_record(B, 20, allowed_paths=["docs/b/"]),
        behaviours={A: f"await:{B}.session;done", B: f"after:{A}=done;done"},
        extra_files={"Makefile": makefile},
        max_lanes=2,
        integration_validations=[f"git push -q {integrated} HEAD:refs/heads/integrated"],
    )
    outcome = run_lanes_over(repo, [], monkeypatch)

    assert outcome.exit_code == 0, outcome.stderr
    assert repo.statuses() == {A: "done", B: "done"}
    replays = outcome.reports[0]["supervisor_validation_replays"]
    assert [(item["command"], item["success"]) for item in replays] == [("make architecture", True)]
    assert len(git(replayed, "for-each-ref", "refs/heads").splitlines()) == 1
    # B landed by a merge, at whose commit the integration validation pushed.
    assert git(integrated, "rev-parse", "refs/heads/integrated") == repo.head()
