"""Recovering a killed run (RA-LANE-009): checkpoints, slices back in the queue, and the run continued.

The rules are pure and judged by their return values: which slices reconcile may put back in the
queue, how a recovery turns reconcile's plan, how a checkpoint is named and recorded, and when a
run marker still names a live run. Keeping a lane's work is judged against a real repository and
a real lane worktree. The whole path is judged against a real ``run_lanes`` process killed with
``kill -9``, as ``test_run_lanes_several.py`` kills one, then ``run_lanes --recover``, then
``run_lanes`` again.
"""

from __future__ import annotations

import contextlib
import dataclasses
import json
import os
import signal
from datetime import datetime, timezone
from pathlib import Path

import pytest

from automation.context import build_context
from automation.supervisor import lane_plan, lane_recovery, lane_workspace, operator_status, policy
from automation.supervisor.run_lanes import child_handoff_dir
from automation.tests.run_lanes_fixtures import (
    QUEUE,
    Repo,
    controller_pid,
    git,
    isolate_environment,
    lane_root,
    make_repo,
    queue_document,
    run_lanes_in_a_process,
    run_lanes_over,
    slice_record,
)
from automation.tests.test_operator_status import snapshot
from automation.tests.test_run_lanes_delegation import child, delegating_repo, plan

A, B, P = "a-slice", "b-slice", "parent"
NOW = "2026-11-29T00:00:00Z"
SHA = "a" * 40
ROOT = Path("/state/boundroom/lanes/0123456789abcdef")


def record(slice_id: str = A, attempt_id: str = "a-1", **changes) -> lane_recovery.AttemptRecord:
    base = lane_recovery.AttemptRecord(
        slice_id=slice_id,
        attempt_id=attempt_id,
        run_id="run-1",
        base_sha=SHA,
        worktree=ROOT / attempt_id,
        branch=lane_workspace.lane_branch(slice_id, attempt_id),
        integration_ref="refs/heads/main",
        started_at=NOW,
        recorded_head=SHA,
    )
    return dataclasses.replace(base, **changes)


def kept_at(item: lane_recovery.AttemptRecord, commit: str) -> lane_recovery.AttemptRecord:
    """*item* with its work kept at *commit*, at the checkpoint ref its run and slice name."""
    return lane_recovery.checkpointed(item, lane_recovery.Checkpoint(lane_recovery.record_checkpoint_ref(item), commit))


def fact(item: lane_recovery.AttemptRecord, landed=None) -> lane_recovery.AttemptFacts:
    return lane_recovery.AttemptFacts(item, True, landed)


def judged(status: str = "done") -> lane_recovery.Judgement:
    return lane_recovery.Judgement("b" * 40, status, NOW)


def integration(method: str, outcome=None) -> lane_recovery.Integration:
    return lane_recovery.Integration(
        lane_recovery.IntegrationMethod(method),
        NOW,
        None if outcome is None else lane_recovery.IntegrationOutcome(outcome),
        None if outcome is None else NOW,
    )


# --- which slices may go back to the queue -------------------------------------------------------------


@pytest.mark.parametrize(
    ("changes", "landed", "requeueable"),
    [
        ({}, None, True),  # never judged: nothing of it can be on the branch
        ({"judgement": judged("blocked")}, None, False),  # a verdict that was never written stays the person's
        ({"judgement": judged()}, False, True),  # judged done, and Git says it never landed
        ({"judgement": judged()}, None, False),  # Git couldn't tell
        ({"judgement": judged(), "integration": integration("merge")}, False, True),
        ({"judgement": judged(), "integration": integration("merge")}, True, False),  # its fast-forward may have landed it
        ({"judgement": judged(), "integration": integration("fast_forward", "refused")}, False, True),
        ({"judgement": judged()}, True, False),  # it landed: done, not requeued
    ],
)
def test_only_a_slice_the_supervisor_is_sure_never_landed_may_go_back_to_the_queue(changes, landed, requeueable):
    item = record(**changes)
    assert lane_recovery.resolve_slice(A, [fact(item, landed)], records_in_doubt=False).requeueable is requeueable


def test_records_in_doubt_never_put_a_slice_back():
    assert lane_recovery.resolve_slice(A, [fact(record())], records_in_doubt=True).requeueable is False
    assert lane_recovery.resolve_slice(A, [], records_in_doubt=False).requeueable is False
    two = [fact(record()), fact(record(attempt_id="a-2"))]
    assert lane_recovery.resolve_slice(A, two, records_in_doubt=False).requeueable is False


# --- how a recovery turns reconcile's plan ------------------------------------------------------------------


def test_a_recovery_queues_what_never_landed_says_where_its_work_is_and_leaves_the_rest_to_reconcile():
    parent = kept_at(record(), "c" * 40)
    child = record(attempt_id="a-1.lexer", parent_attempt_id="a-1", child_id="lexer")
    child = kept_at(child, "d" * 40)
    blocked = record(B, "b-1", judgement=judged("blocked"))
    queue = queue_document([slice_record(A, 10, status="in_progress"), slice_record(B, 20, status="in_progress")])
    plan = lane_recovery.decide_reconcile(queue, [fact(parent), fact(child), fact(blocked)], [])
    by_id = {item.attempt_id: item for item in (parent, child, blocked)}

    recovered = lane_recovery.decide_recover(plan, by_id)

    slices = {item.slice_id: item for item in recovered.slices}
    assert (slices[A].queue_status, slices[A].reason_code, slices[A].worktrees) == ("queued", "lane_recovered", ())
    assert "refs/boundroom/checkpoints/run-1/a-slice (" + "c" * 40 + ")" in slices[A].reason
    assert "refs/boundroom/checkpoints/run-1/a-slice.lexer (" + "d" * 40 + ")" in slices[A].reason
    assert slices[B] == next(item for item in plan.slices if item.slice_id == B)  # reconcile's failed, unchanged
    closures = {item.attempt_id: item for item in recovered.closures}
    assert closures["a-1"].queue_status == closures["a-1.lexer"].queue_status == "queued"
    assert closures["a-1"].reason.startswith("lane_recovered: The run stopped before attempt a-1 finished")
    assert closures["a-1.lexer"].reason.startswith("Child lane lexer of attempt a-1; its slice: lane_recovered: ")
    assert closures["b-1"].queue_status == "failed"


def test_a_slice_that_stays_failed_but_whose_lanes_go_says_so_and_where_its_work_is():
    blocked = kept_at(record(B, "b-1", judgement=judged("blocked")), "e" * 40)
    left = record("c-slice", "c-1")  # the queue already records it failed: reconcile leaves it alone
    queue = queue_document([slice_record(B, 20, status="in_progress"), slice_record("c-slice", 30, status="failed")])
    plan = lane_recovery.decide_reconcile(queue, [fact(blocked), fact(left)], [])

    recovered = lane_recovery.decide_recover(plan, {"b-1": blocked, "c-1": left}, {B, "c-slice"})

    (item,) = recovered.slices
    assert (item.queue_status, item.worktrees) == ("failed", ())
    assert "Its worktree, if any, is kept" not in item.reason
    assert item.reason.endswith(
        f"run_lanes --recover removed its worktree. Its work is kept at refs/boundroom/checkpoints/run-1/b-slice ({'e' * 40})."
    )
    closures = {closure.attempt_id: closure for closure in recovered.closures}
    assert closures["b-1"].reason == "supervisor_error: " + item.reason
    assert closures["c-1"] == lane_recovery.RecordClosure(
        "c-1", "failed", "The queue already records failed. run_lanes --recover removed its worktree. It left no work to keep."
    )


def test_a_landed_slices_child_that_wasnt_done_is_kept_and_removed_as_any_other():
    landed = record(judgement=judged(), recorded_head="b" * 40)
    done_child = record(attempt_id="a-1.x", parent_attempt_id="a-1", child_id="x", judgement=judged())
    failed_child = record(attempt_id="a-1.y", parent_attempt_id="a-1", child_id="y")
    queue = queue_document([slice_record(A, 10, status="in_progress")])
    plan = lane_recovery.decide_reconcile(queue, [fact(landed, True), fact(done_child), fact(failed_child)], [])
    assert [item.attempt_id for item in lane_recovery.to_preserve(plan, [landed, done_child, failed_child])] == ["a-1.y"]


def test_a_runner_round_trips_and_a_bad_one_is_refused():
    item = lane_recovery.with_runner(record(worktree=Path("/lanes/a-1")), lane_recovery.Runner(4242, "proc:99"))
    assert lane_recovery.from_json(lane_recovery.to_json(item)) == item
    for bad in ({"pid": 0, "process_start": None}, {"pid": "12", "process_start": None}, {"pid": 3, "process_start": 7}):
        with pytest.raises(lane_recovery.AttemptRecordError):
            lane_recovery.from_json(lane_recovery.to_json(item) | {"runner": bad})


def test_procs_start_time_is_its_22nd_field_whatever_the_command_name_holds():
    stat = "4242 (agent (x) y) S 1 4242 4242 0 -1 4194560 " + " ".join(["0"] * 12) + " 987654 0"
    assert lane_recovery.proc_start(stat) == "proc:987654"
    assert lane_recovery.proc_start("4242 (agent) S 1") is None


def test_a_slice_with_no_work_to_keep_says_so():
    queue = queue_document([slice_record(A, 10, status="in_progress")])
    plan = lane_recovery.decide_reconcile(queue, [fact(record())], [])
    (item,) = lane_recovery.decide_recover(plan, {"a-1": record()}).slices
    assert item.reason.endswith("It left no work to keep.")


def test_a_landed_slice_keeps_its_worktree_out_of_the_checkpoints():
    landed = record(judgement=judged(), recorded_head="b" * 40)
    other = record(B, "b-1")
    queue = queue_document([slice_record(A, 10, status="in_progress"), slice_record(B, 20, status="in_progress")])
    plan = lane_recovery.decide_reconcile(queue, [fact(landed, True), fact(other)], [])
    assert [item.attempt_id for item in lane_recovery.to_preserve(plan, [landed, other])] == ["b-1"]


# --- checkpoints in the record ----------------------------------------------------------------------------------


def test_a_childs_checkpoint_is_named_by_its_parents_slice_and_its_id():
    lexer = record(attempt_id="a-1.lexer", parent_attempt_id="a-1", child_id="lexer")
    assert lane_recovery.record_checkpoint_ref(record()) == "refs/boundroom/checkpoints/run-1/a-slice"
    assert lane_recovery.record_checkpoint_ref(lexer) == "refs/boundroom/checkpoints/run-1/a-slice.lexer"


def test_a_checkpoint_round_trips_and_a_record_without_one_writes_none():
    plain = record(worktree=Path("/lanes/a-1"))
    assert lane_recovery.to_json(plain)["checkpoint"] is None
    kept = kept_at(plain, "c" * 40)
    data = lane_recovery.to_json(kept)
    assert data["checkpoint"] == {"ref": "refs/boundroom/checkpoints/run-1/a-slice", "commit": "c" * 40}
    assert lane_recovery.from_json(data) == kept


@pytest.mark.parametrize(
    "checkpoint",
    [
        {"ref": "refs/heads/main", "commit": "c" * 40},
        {"ref": "refs/boundroom/checkpoints/run-1/a-slice", "commit": "not-a-sha"},
        "refs/boundroom/checkpoints/run-1/a-slice",
    ],
)
def test_a_checkpoint_that_names_another_ref_or_no_commit_is_refused(checkpoint):
    data = lane_recovery.to_json(record(worktree=Path("/lanes/a-1"))) | {"checkpoint": checkpoint}
    with pytest.raises(lane_recovery.AttemptRecordError):
        lane_recovery.from_json(data)


def test_a_marker_keeps_its_process_start_and_an_older_marker_without_one_still_reads(tmp_path):
    marker = lane_recovery.RunMarker("run-1", 4242, NOW, "Sun Nov 29 08:00:00 2026")
    lane_recovery.write_run_marker(tmp_path, marker)
    assert lane_recovery.read_run_marker(tmp_path) == marker
    (tmp_path / lane_recovery.RUN_MARKER).write_text(json.dumps({"run_id": "r", "pid": 1, "started_at": NOW}))
    assert lane_recovery.read_run_marker(tmp_path) == lane_recovery.RunMarker("r", 1, NOW, None)
    (tmp_path / lane_recovery.RUN_MARKER).write_text(json.dumps({"run_id": "r", "pid": 1, "started_at": NOW, "process_start": 7}))
    assert lane_recovery.read_run_marker(tmp_path) is None


# --- keeping a lane's work, in a real repository ---------------------------------------------------------------


@pytest.fixture
def state(tmp_path, monkeypatch) -> Path:
    path = tmp_path / "state"
    isolate_environment(monkeypatch, path)
    return path.resolve()


def lane(tmp_path: Path) -> tuple[Repo, lane_workspace.LaneWorkspace]:
    repo = make_repo(tmp_path / "case", queue_document([slice_record(A, 10)]))
    workspace = lane_workspace.create(repo.root, A, "a-1", repo.head(), dict(os.environ))
    return repo, workspace


def kept(repo: Repo, workspace: lane_workspace.LaneWorkspace) -> str | None:
    return lane_workspace.preserve(repo.root, workspace.path, workspace.branch, workspace.base_sha, dict(os.environ), "keep")


def test_a_lane_at_its_base_with_nothing_uncommitted_has_nothing_to_keep_and_is_removed(tmp_path, state):
    repo, workspace = lane(tmp_path)
    assert kept(repo, workspace) is None
    lane_workspace.remove_preserved(repo.root, workspace, dict(os.environ), kept_at=None)
    assert not workspace.path.exists() and lane_workspace.branch_head(repo.root, workspace.branch, dict(os.environ)) is None


def test_uncommitted_work_is_committed_from_a_temporary_index_and_the_worktree_is_left_as_it_was(tmp_path, state):
    repo, workspace = lane(tmp_path)
    (workspace.path / "docs/draft.md").write_text("draft\n", encoding="utf-8")
    (workspace.path / "docs/README.md").write_text("edited\n", encoding="utf-8")
    status_before = git(workspace.path, "status", "--porcelain")

    commit = kept(repo, workspace)

    assert commit is not None and commit != workspace.base_sha
    assert git(workspace.path, "status", "--porcelain") == status_before  # its index and files untouched
    assert git(workspace.path, "rev-parse", "HEAD") == workspace.base_sha  # and its branch
    assert git(repo.root, "show", f"{commit}:docs/draft.md") == "draft"
    assert git(repo.root, "show", f"{commit}:docs/README.md") == "edited"
    assert git(repo.root, "rev-parse", f"{commit}^") == workspace.base_sha
    with pytest.raises(lane_workspace.LaneRefused, match="uncommitted changes no checkpoint keeps"):
        lane_workspace.remove_preserved(repo.root, workspace, dict(os.environ), kept_at=None)
    lane_workspace.remove_preserved(repo.root, workspace, dict(os.environ), kept_at=commit)
    assert not workspace.path.exists()


def test_committed_work_is_kept_at_its_head_and_its_branch_goes_only_once_a_checkpoint_holds_it(tmp_path, state):
    repo, workspace = lane(tmp_path)
    (workspace.path / "docs/new.md").write_text("new\n", encoding="utf-8")
    git(workspace.path, "add", "docs/new.md")
    git(workspace.path, "commit", "-q", "-m", "lane work")
    head = git(workspace.path, "rev-parse", "HEAD")

    assert kept(repo, workspace) == head  # nothing uncommitted: the head itself
    with pytest.raises(lane_workspace.LaneRefused, match="no checkpoint holds"):
        lane_workspace.remove_preserved(repo.root, workspace, dict(os.environ), kept_at=workspace.base_sha)
    lane_workspace.set_ref(repo.root, "refs/boundroom/checkpoints/run-1/a-slice", head, dict(os.environ))
    lane_workspace.remove_preserved(repo.root, workspace, dict(os.environ), kept_at=head)
    assert git(repo.root, "rev-parse", "refs/boundroom/checkpoints/run-1/a-slice") == head
    assert lane_workspace.branch_head(repo.root, workspace.branch, dict(os.environ)) is None


def test_a_lane_whose_worktree_is_gone_is_kept_at_its_branch(tmp_path, state):
    repo, workspace = lane(tmp_path)
    (workspace.path / "docs/new.md").write_text("new\n", encoding="utf-8")
    git(workspace.path, "add", "docs/new.md")
    git(workspace.path, "commit", "-q", "-m", "lane work")
    head = git(workspace.path, "rev-parse", "HEAD")
    git(repo.root, "worktree", "remove", "--force", str(workspace.path))
    assert kept(repo, workspace) == head
    assert lane_workspace.work_head(repo.root, workspace.path, workspace.branch, dict(os.environ)) == (head, False)


def test_a_worktree_left_on_a_detached_head_is_kept_with_its_branchs_commits_too(tmp_path, state):
    repo, workspace = lane(tmp_path)
    (workspace.path / "docs/on-branch.md").write_text("branch\n", encoding="utf-8")
    git(workspace.path, "add", "docs/on-branch.md")
    git(workspace.path, "commit", "-q", "-m", "on the branch")
    tip = git(workspace.path, "rev-parse", "HEAD")
    git(workspace.path, "checkout", "-q", "--detach", workspace.base_sha)
    (workspace.path / "docs/detached.md").write_text("detached\n", encoding="utf-8")

    commit = kept(repo, workspace)

    assert commit is not None
    assert git(repo.root, "log", "-1", "--format=%P", commit).split() == [workspace.base_sha, tip]
    assert git(repo.root, "show", f"{commit}:docs/detached.md") == "detached"
    lane_workspace.remove_preserved(repo.root, workspace, dict(os.environ), kept_at=commit)  # the branch's head is in it
    assert lane_workspace.branch_head(repo.root, workspace.branch, dict(os.environ)) is None


def test_a_worktree_that_changed_after_its_checkpoint_is_not_removed(tmp_path, state):
    repo, workspace = lane(tmp_path)
    (workspace.path / "docs/draft.md").write_text("draft\n", encoding="utf-8")
    commit = kept(repo, workspace)
    (workspace.path / "docs/later.md").write_text("written after the checkpoint\n", encoding="utf-8")
    with pytest.raises(lane_workspace.LaneRefused, match="changed after its checkpoint"):
        lane_workspace.remove_preserved(repo.root, workspace, dict(os.environ), kept_at=commit)
    assert (workspace.path / "docs/later.md").exists()


def test_a_ref_naming_another_commit_is_never_moved_and_one_naming_the_same_is_left(tmp_path, state):
    repo, workspace = lane(tmp_path)
    (workspace.path / "docs/draft.md").write_text("draft\n", encoding="utf-8")
    commit = kept(repo, workspace)
    assert commit is not None
    ref = "refs/boundroom/checkpoints/run-1/a-slice"
    lane_workspace.set_ref(repo.root, ref, workspace.base_sha, dict(os.environ))
    with pytest.raises(lane_workspace.LaneRefused, match="it names"):
        lane_workspace.set_ref(repo.root, ref, commit, dict(os.environ))
    lane_workspace.set_ref(repo.root, ref, workspace.base_sha, dict(os.environ))  # the same commit: left as it is
    lane_workspace.set_ref(repo.root, ref, commit, dict(os.environ), previous=workspace.base_sha)  # its own record's
    assert git(repo.root, "rev-parse", ref) == commit


def test_an_invalid_ref_name_is_refused_before_anything_is_written(tmp_path, state):
    repo, _ = lane(tmp_path)
    with pytest.raises(lane_workspace.LaneRefused):
        lane_workspace.set_ref(repo.root, "refs/boundroom/checkpoints/bad..name", repo.head(), dict(os.environ))


# --- a killed run, recovered and continued ---------------------------------------------------------------------


def lanes_repo(tmp_path: Path) -> Repo:
    document = queue_document(
        [slice_record(A, 10, allowed_paths=["docs/a/"], max_files_changed=2), slice_record(B, 20, allowed_paths=["docs/b/"])],
        max_lanes=2,
        integration_validations=["true"],
        handoff_timeout_seconds=600,
    )
    return make_repo(tmp_path / "case", document)


def stop_runners(repo: Repo, *slice_ids: str) -> None:
    for slice_id in slice_ids or (A, B):  # the runners the killed controller left behind
        with contextlib.suppress(ProcessLookupError, FileNotFoundError):
            os.killpg(int((repo.snapshots / f"{slice_id}.session").read_text(encoding="utf-8")), signal.SIGKILL)


def by_lane(state: Path) -> dict[str, lane_recovery.AttemptRecord]:
    """Every attempt record, by its child id, or its slice id for a slice's own."""
    loaded = lane_recovery.read_records(lane_root(state))
    return {(item.child_id or item.slice_id): item for item in loaded if isinstance(item, lane_recovery.AttemptRecord)}


def records(state: Path) -> dict[str, lane_recovery.AttemptRecord]:
    loaded = lane_recovery.read_records(lane_root(state))
    return {item.slice_id: item for item in loaded if isinstance(item, lane_recovery.AttemptRecord)}


def test_a_killed_run_is_recovered_with_its_work_at_checkpoints_and_then_continues(tmp_path, state, monkeypatch):
    repo = lanes_repo(tmp_path)
    # A commits its file, leaves a draft uncommitted and kills the supervisor once B's runner runs; B has done nothing.
    repo.behave({A: f"await:{B}.session;work-kill9:{controller_pid(repo)}", B: "sleep"})
    try:
        recovered_and_continued(repo, state, monkeypatch)
    finally:
        stop_runners(repo)  # only if the recovery didn't


def recovered_and_continued(repo: Repo, state: Path, monkeypatch) -> None:
    killed = run_lanes_in_a_process(repo, [])
    assert killed.returncode == -9, killed.stdout + killed.stderr
    # The killed controller's runners still run: A's agent waits to be stopped, and B's sleeps.
    sessions = {slice_id: int((repo.snapshots / f"{slice_id}.session").read_text(encoding="utf-8")) for slice_id in (A, B)}
    assert all(lane_workspace.group_alive(group) for group in sessions.values())
    before = records(state)
    run_id = before[A].run_id
    status = operator_status.collect(repo.root, QUEUE, environ=dict(os.environ), operator_file=None)
    assert status["lanes"]["next_step"] == "recover" and status["lanes"]["run"]["in_progress"] is False

    # A dry run says what it would do, and changes nothing.
    untouched = snapshot(state, repo.root)
    dry = run_lanes_over(repo, ["--recover", "--dry-run"], monkeypatch)
    assert dry.exit_code == 0, dry.stderr
    planned = json.loads(dry.stdout)
    assert planned["applied"] is False
    assert sorted(planned["recover"]["stopped_runners"]) == sorted(item.attempt_id for item in before.values())
    (would,) = planned["recover"]["checkpoints"]
    assert (would["slice_id"], would["ref"], would["uncommitted"]) == (A, f"refs/boundroom/checkpoints/{run_id}/{A}", True)
    assert would["commit"] == git(repo.root, "rev-parse", before[A].branch)  # the branch's head; the draft would go on top
    assert snapshot(state, repo.root) == untouched
    assert all(lane_workspace.group_alive(group) for group in sessions.values())  # a dry run stops nothing

    recovered = run_lanes_over(repo, ["--recover"], monkeypatch)
    assert recovered.exit_code == 0, recovered.stderr
    report = json.loads(recovered.stdout)
    assert report["applied"] is True and report["kept_worktrees"] == []
    # It stopped the runners the killed run left before keeping anything, so nothing writes into a lane after.
    assert sorted(report["recover"]["stopped_runners"]) == sorted(item.attempt_id for item in before.values())
    assert not any(lane_workspace.group_alive(group) for group in sessions.values())
    assert report["recover"]["run"]["run_id"] == run_id
    (checkpoint,) = report["recover"]["checkpoints"]
    assert (checkpoint["slice_id"], checkpoint["ref"]) == (A, f"refs/boundroom/checkpoints/{run_id}/{A}")
    # The ref holds A's commit and, on top, the draft it never committed.
    assert git(repo.root, "rev-parse", checkpoint["ref"]) == checkpoint["commit"]
    assert git(repo.root, "show", f"{checkpoint['commit']}:docs/a/{A}.md") == "change"
    assert git(repo.root, "show", f"{checkpoint['commit']}:docs/a/{A}.md.draft") == "uncommitted draft"
    assert {item["slice_id"]: item["queue_status"] for item in report["recover"]["slices"]} == {A: "queued", B: "queued"}
    assert repo.statuses() == {A: "queued", B: "queued"}
    after = records(state)
    assert all(item.closure is not None and item.closure.queue_status == "queued" for item in after.values())
    closure = after[A].closure
    assert closure is not None and closure.reason.startswith("lane_recovered: ")
    assert after[A].checkpoint == lane_recovery.Checkpoint(checkpoint["ref"], checkpoint["commit"])
    assert after[B].checkpoint is None  # it left nothing to keep
    assert sorted(report["removed_worktrees"]) == sorted(str(item.worktree) for item in before.values())
    assert not any(item.worktree.exists() for item in before.values())
    assert git(repo.root, "branch", "--list", "boundroom/lane/*") == ""
    assert lane_recovery.read_run_marker(lane_root(state)) is None
    assert operator_status.collect(repo.root, QUEUE, environ=dict(os.environ), operator_file=None)["lanes"]["next_step"] == "none"

    # Then the queue continues, from the branch as it was: the checkpoint is for a person.
    repo.behave({A: "done", B: "done"})
    continued = run_lanes_over(repo, [], monkeypatch)
    assert continued.exit_code == 0, continued.stderr
    assert repo.statuses() == {A: "done", B: "done"}
    assert git(repo.root, "rev-parse", checkpoint["ref"]) == checkpoint["commit"]


class Crash(BaseException):
    """A recovery killed midway, as kill -9 would leave it."""


def left_by_a_killed_run(repo: Repo, *lanes: tuple[str, str]) -> dict[str, lane_recovery.AttemptRecord]:
    """What a killed run leaves, made directly: each (slice, child id or "") gets an open record and a lane worktree.

    The first lane of each slice is its own; a lane with a child id is that slice's child lane. Its
    slice is ``in_progress`` in the queue. Built without a runner, so the test costs no agent process.
    """
    environ, base, now = dict(os.environ), repo.head(), datetime.now(timezone.utc)
    root = lane_workspace.lane_root(repo.root, environ)
    made: dict[str, lane_recovery.AttemptRecord] = {}
    for slice_id, child_id in lanes:
        if child_id:
            parent = made[slice_id]
            item = lane_recovery.new_child_attempt(
                parent=parent,
                child_id=child_id,
                attempt_id=lane_plan.child_attempt_id(parent.attempt_id, child_id),
                base_sha=base,
                lane_root=root,
                now=now,
            )
        else:
            item = lane_recovery.new_attempt(
                slice_id=slice_id,
                attempt_id=f"{slice_id}-1",
                run_id="run-killed",
                base_sha=base,
                lane_root=root,
                integration_ref="refs/heads/main",
                now=now,
            )
        lane_recovery.write_record(root, item, new=True)
        beside = {record.worktree for record in made.values()}
        lane_workspace.create(repo.root, slice_id, item.attempt_id, base, environ, beside)
        made[child_id or slice_id] = item
    queue = json.loads(repo.queue.read_text(encoding="utf-8"))
    for item in queue["slices"]:
        if any(slice_id == item["slice_id"] for slice_id, _ in lanes):
            item["status"] = "in_progress"
    repo.queue.write_text(json.dumps(queue, indent=2) + "\n", encoding="utf-8")
    return made


def work_in(worktree: Path, committed: str, draft: str) -> None:
    """A lane's work: one file committed, one left uncommitted."""
    (worktree / committed).parent.mkdir(parents=True, exist_ok=True)
    (worktree / committed).write_text("committed\n", encoding="utf-8")
    git(worktree, "add", committed)
    git(worktree, "commit", "-q", "-m", "lane work")
    (worktree / draft).write_text("uncommitted draft\n", encoding="utf-8")


def test_a_recovery_killed_after_closing_the_records_is_finished_by_the_next(tmp_path, state, monkeypatch):
    repo = lanes_repo(tmp_path)
    made = left_by_a_killed_run(repo, (A, ""), (B, ""))
    work_in(made[A].worktree, "docs/a/a.md", "docs/a/draft.md")
    lanes = [item.worktree for item in made.values()]

    def killed(*args, **kwargs):
        raise Crash("killed before removing any lane")

    with monkeypatch.context() as crashing:
        crashing.setattr(lane_workspace, "remove_preserved", killed)
        with pytest.raises(Crash):
            run_lanes_over(repo, ["--recover"], monkeypatch)
    assert repo.statuses() == {A: "queued", B: "queued"}  # the records are closed, the lanes still there
    assert all(path.exists() for path in lanes)
    assert "lane worktree" in run_lanes_over(repo, [], monkeypatch).stderr  # run_lanes refuses the kept lanes

    finished = json.loads(run_lanes_over(repo, ["--recover"], monkeypatch).stdout)
    assert finished["recover"]["slices"] == [] and finished["kept_worktrees"] == []
    assert sorted(finished["removed_worktrees"]) == sorted(str(path) for path in lanes)
    assert git(repo.root, "branch", "--list", "boundroom/lane/*") == ""
    assert git(repo.root, "show", "refs/boundroom/checkpoints/run-killed/a-slice:docs/a/draft.md") == "uncommitted draft"


@pytest.mark.parametrize("spelled", ["relative", "absolute"])
def test_a_recovered_slices_next_bundle_shows_the_handoff_its_killed_run_left(tmp_path, state, monkeypatch, spelled):
    # With a relative --handoff-dir the killed run's handoff is in the lane's worktree, and recovery keeps it beside
    # the handoffs as <name>.recovered.json; with an absolute one the runner wrote it straight into the handoff
    # directory. Either way the slice, queued again, sees it as its last attempt.
    repo = lanes_repo(tmp_path)
    made = left_by_a_killed_run(repo, (A, ""))
    handoff_dir = repo.root / "automation/handoffs"
    written = (made[A].worktree if spelled == "relative" else repo.root) / "automation/handoffs"
    written.mkdir(parents=True, exist_ok=True)
    name = policy.make_handoff_filename(A, "20261129T000000Z")
    handoff = {
        "slice_id": A,
        "status": "blocked",
        "summary": "Stopped: the fixture needs a key.",
        "files_touched": [],
        "validations_passed": [],
        "validations_failed": ["make test"],
        "recommended_next_slice": "",
        "recommended_next_reason": "",
        "timestamp": "2026-11-29T00:00:00Z",
        "risks": [],
    }
    (written / name).write_text(json.dumps(handoff), encoding="utf-8")
    flags = ["--recover"] + ([] if spelled == "relative" else ["--handoff-dir", str(handoff_dir)])

    outcome = run_lanes_over(repo, flags, monkeypatch)

    assert outcome.exit_code == 0, outcome.stderr
    assert repo.statuses() == {A: "queued", B: "queued"}
    kept = sorted(path.name for path in handoff_dir.glob("*.json"))
    assert kept == [name.replace(".json", ".recovered.json") if spelled == "relative" else name]
    bundle = build_context.build_context_bundle(
        repo_root=repo.root,
        queue_path=repo.queue,
        handoff_dir=handoff_dir,
        slice_id=A,
        now=lambda: datetime(2026, 12, 1, tzinfo=timezone.utc),
    )
    assert bundle["previous_attempt"]["summary"] == "Stopped: the fixture needs a key."
    assert bundle["previous_attempt_summary"].startswith(
        "- The latest handoff this slice left, from the run started at `20261129T000000Z`, reported `blocked`.\n"
    )


def test_a_killed_delegating_slice_keeps_its_childs_work_at_the_childs_ref(tmp_path, state, monkeypatch):
    repo = delegating_repo(tmp_path, {})
    made = left_by_a_killed_run(repo, (P, ""), (P, "lexer"))
    work_in(made["lexer"].worktree, "src/lexer/lexer.md", "src/lexer/draft.md")
    handoffs = child_handoff_dir(made["lexer"].worktree.parent, made["lexer"].attempt_id)
    handoffs.mkdir(parents=True)
    own = handoffs / policy.make_handoff_filename(f"{P}.lexer", "20261129T000000Z")
    own.write_text("{}", encoding="utf-8")

    report = json.loads(run_lanes_over(repo, ["--recover"], monkeypatch).stdout)

    (checkpoint,) = report["recover"]["checkpoints"]  # the parent changed nothing
    assert (checkpoint["child_id"], checkpoint["ref"]) == ("lexer", f"refs/boundroom/checkpoints/run-killed/{P}.lexer")
    assert git(repo.root, "show", f"{checkpoint['commit']}:src/lexer/draft.md") == "uncommitted draft"
    assert repo.statuses() == {P: "queued"}
    assert report["kept_worktrees"] == [] and not any(item.worktree.exists() for item in made.values())
    assert (repo.root / "automation/handoffs" / own.name).read_text(encoding="utf-8") == "{}"  # the child's handoff, kept
    closure = by_lane(state)["lexer"].closure
    assert closure is not None and closure.reason.startswith("Child lane lexer of attempt ")


def test_a_really_killed_delegating_run_stops_the_childs_runner_and_keeps_its_work(tmp_path, state, monkeypatch):
    repo = delegating_repo(tmp_path, {})
    repo.behave({P: plan(child("lexer", "src/lexer/")), f"{P}.lexer": f"work-kill9:{controller_pid(repo)}"})
    try:
        killed = run_lanes_in_a_process(repo, [])
        assert killed.returncode == -9, killed.stdout + killed.stderr
        group = int((repo.snapshots / f"{P}.lexer.session").read_text(encoding="utf-8"))
        assert lane_workspace.group_alive(group)  # the child's runner outlived the controller
        found = by_lane(state)
        assert found["lexer"].runner is not None and found["lexer"].runner.pid == group  # the controller recorded it

        report = json.loads(run_lanes_over(repo, ["--recover"], monkeypatch).stdout)

        assert found["lexer"].attempt_id in report["recover"]["stopped_runners"] and not lane_workspace.group_alive(group)
        (checkpoint,) = report["recover"]["checkpoints"]
        assert checkpoint["ref"] == f"refs/boundroom/checkpoints/{found[P].run_id}/{P}.lexer"
        assert git(repo.root, "show", f"{checkpoint['commit']}:src/lexer/{P}.lexer.md.draft") == "uncommitted draft"
        assert repo.statuses() == {P: "queued"} and report["kept_worktrees"] == []
    finally:
        stop_runners(repo, P, f"{P}.lexer")


def test_recover_refuses_while_the_marker_names_a_live_run(tmp_path, state, monkeypatch):
    repo = lanes_repo(tmp_path)
    root = lane_workspace.lane_root(repo.root, dict(os.environ))
    me = lane_recovery.RunMarker("run-live", os.getpid(), NOW, lane_recovery.process_start(os.getpid()))
    lane_recovery.write_run_marker(root, me)
    outcome = run_lanes_over(repo, ["--recover"], monkeypatch)
    assert outcome.exit_code == 2
    assert f"run run-live (pid {os.getpid()}) still runs" in outcome.stderr
    assert lane_recovery.read_run_marker(root) == me


def test_recover_with_nothing_to_recover_changes_nothing_and_says_to_continue(tmp_path, state, monkeypatch):
    repo = lanes_repo(tmp_path)
    outcome = run_lanes_over(repo, ["--recover"], monkeypatch)
    assert outcome.exit_code == 0, outcome.stderr
    report = json.loads(outcome.stdout)
    assert (report["recover"]["slices"], report["recover"]["checkpoints"], report["next"]) == (
        [],
        [],
        "run run_lanes to continue the queue",
    )
    assert repo.statuses() == {A: "queued", B: "queued"}


def test_recover_and_reconcile_are_one_at_a_time(tmp_path, state, monkeypatch):
    repo = lanes_repo(tmp_path)
    outcome = run_lanes_over(repo, ["--recover", "--reconcile"], monkeypatch)
    assert outcome.exit_code == 64 and "--recover reconciles too" in outcome.stderr
