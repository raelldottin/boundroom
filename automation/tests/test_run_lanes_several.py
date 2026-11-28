"""Several lanes at once (SPEC-014 RA-LANE-006), against real Git, a real lane root and the scripted agent.

What a second lane adds: admission beside running lanes (overlap, holding, exclusive slices, the
budget), the merge onto a branch another lane moved, the integration validations at the merge
commit, the two new failure reasons, a lane that finishes after another stopped the run, and
interrupts and reconcile with several attempts in flight.

Lanes are ordered by what happened, never by time: an agent waits for another's snapshot file or for
a status in the queue (``run_lanes_fixtures``). The agent is a script; nothing else is a double.
"""

from __future__ import annotations

import contextlib
import json
import os
import signal
import subprocess
import sys
import time
from pathlib import Path

import pytest

from automation.supervisor import lane_recovery, policy, run_next
from automation.tests.run_lanes_fixtures import (
    QUEUE,
    REPO_ROOT,
    Repo,
    git,
    isolate_environment,
    lane_root,
    make_repo,
    queue_document,
    run_lanes_over,
    run_next_over,
    slice_record,
)

A, B, C = "a-slice", "b-slice", "c-slice"
MAIN = "refs/heads/main"
INTERRUPTED = "supervisor_error: The run was interrupted and its runner was stopped."


@pytest.fixture
def state(tmp_path, monkeypatch) -> Path:
    path = tmp_path / "state"
    isolate_environment(monkeypatch, path)
    return path.resolve()


def lanes_repo(
    tmp_path: Path, behaviours: dict[str, str], *slices: dict, max_lanes: int = 2, validations=("true",), **policy
) -> Repo:
    # A runner timeout longer than the scripted agent's own wait, so a barrier that never opens says so.
    policy.setdefault("handoff_timeout_seconds", 600)
    document = queue_document(list(slices), max_lanes=max_lanes, integration_validations=list(validations), **policy)
    repo = make_repo(tmp_path / "case", document)
    repo.behave(behaviours)
    return repo


def at(slice_id: str, priority: int, directory: str, **fields) -> dict:
    return slice_record(slice_id, priority, allowed_paths=[directory], **fields)


def seen(repo: Repo, slice_id: str) -> dict[str, str]:
    """The statuses the queue held when *slice_id*'s runner started."""
    snapshot = json.loads((repo.snapshots / f"{slice_id}.json").read_text(encoding="utf-8"))
    return {item["slice_id"]: item["status"] for item in snapshot["slices"]}


def records(state: Path) -> dict[str, lane_recovery.AttemptRecord]:
    loaded = lane_recovery.read_records(lane_root(state))
    assert all(isinstance(item, lane_recovery.AttemptRecord) for item in loaded), loaded
    return {item.slice_id: item for item in loaded if isinstance(item, lane_recovery.AttemptRecord)}


def method(record: lane_recovery.AttemptRecord) -> lane_recovery.IntegrationMethod:
    assert record.integration is not None
    return record.integration.method


def judged_head(record: lane_recovery.AttemptRecord) -> str:
    assert record.judgement is not None
    return record.judgement.head


def lane_branches(repo: Repo) -> list[str]:
    return git(repo.root, "branch", "--list", "boundroom/lane/*", "--format=%(refname:short)").split()


def is_ancestor(repo: Repo, commit: str, ref: str = "HEAD") -> bool:
    return subprocess.run(["git", "-C", str(repo.root), "merge-base", "--is-ancestor", commit, ref], check=False).returncode == 0


def run_lanes_merge_worktree(record: lane_recovery.AttemptRecord) -> Path:
    return record.worktree.with_name(record.worktree.name + ".merge")


def wait_for_file(path: Path) -> None:
    """A barrier on what another process wrote, bounded so a broken test fails instead of hanging."""
    deadline = time.monotonic() + 120
    while not path.exists():
        assert time.monotonic() < deadline, f"{path} never appeared"
        time.sleep(0.02)


def group_alive(session_file: Path) -> bool:
    try:
        os.killpg(int(session_file.read_text(encoding="utf-8")), 0)
    except ProcessLookupError:
        return False
    return True


# --- merging lanes -----------------------------------------------------------------------------------


def test_two_disjoint_lanes_run_together_and_both_land_the_second_by_a_merge(tmp_path, state, monkeypatch):
    validated = tmp_path / "validated-at"
    repo = lanes_repo(
        tmp_path,
        {A: f"await:{B}.session;done", B: f"after:{A}=done;done"},
        at(A, 10, "docs/a/"),
        at(B, 20, "docs/b/"),
        validations=[f"git rev-parse HEAD >> {validated}"],
    )
    base = repo.head()
    outcome = run_lanes_over(repo, [], monkeypatch)

    assert outcome.exit_code == 0, outcome.stderr
    assert repo.statuses() == {A: "done", B: "done"}
    assert seen(repo, B)[A] == "in_progress"  # B's runner started while A's lane was running
    by_slice = records(state)
    first, second = judged_head(by_slice[A]), judged_head(by_slice[B])
    # A landed first, by a fast-forward; B by a merge commit whose parents are the judged heads, as they were.
    assert git(repo.root, "rev-parse", "HEAD^") == first and git(repo.root, "rev-parse", f"{first}^") == base
    assert git(repo.root, "log", "-1", "--format=%P").split() == [first, second]
    assert git(repo.root, "rev-parse", f"{second}^") == base  # B's own commit kept its SHA (invariant 7)
    assert [method(by_slice[A]), method(by_slice[B])] == [
        lane_recovery.IntegrationMethod.FAST_FORWARD,
        lane_recovery.IntegrationMethod.MERGE,
    ]
    # The controller authored it, with the repository's identity and no trailer.
    merge = repo.head()
    assert git(repo.root, "log", "-1", "--format=%an <%ae>|%B|%(trailers)") == (
        f"t <t@example.invalid>|Merge slice {B} from lane {by_slice[B].attempt_id}\n|"
    )
    # The integration validations ran once, at the merge commit; a fast-forward runs none.
    assert validated.read_text(encoding="utf-8").split() == [merge]
    assert [report["lane"]["merge_commit"] for report in outcome.reports] == [None, merge]
    assert [report["slice_id"] for report in outcome.reports] == [A, B]
    assert lane_branches(repo) == [] and not by_slice[B].worktree.exists()


def test_an_overlapping_slice_is_held_until_the_lane_it_overlaps_ends(tmp_path, state, monkeypatch):
    repo = lanes_repo(
        tmp_path,
        {A: f"await:{C}.session;done"},
        at(A, 10, "docs/"),
        at(B, 20, "docs/b/"),
        at(C, 30, "src/"),
    )
    dry = run_lanes_over(repo, ["--dry-run"], monkeypatch)
    assert f"lanes: ceiling 2; would start {A}, {C}\nlanes: held {B} (overlap by {A})\n" in dry.stderr

    outcome = run_lanes_over(repo, [], monkeypatch)
    assert outcome.exit_code == 0, outcome.stderr
    assert repo.statuses() == {A: "done", B: "done", C: "done"}
    assert seen(repo, C)[A] == "in_progress"  # C ran beside A
    assert seen(repo, B)[A] == "done"  # B waited for A, whose paths it shares


def test_an_exclusive_slice_waits_for_running_lanes_and_runs_alone(tmp_path, state, monkeypatch):
    repo = lanes_repo(
        tmp_path,
        {},
        at(A, 10, "src/"),
        at(B, 20, "docs/b/", exclusive=True),
        at(C, 30, "docs/c/"),
    )
    outcome = run_lanes_over(repo, [], monkeypatch)
    assert outcome.exit_code == 0, outcome.stderr
    assert repo.statuses() == {A: "done", B: "done", C: "done"}
    assert seen(repo, B)[A] == "done"  # the exclusive slice let the running lane drain
    assert seen(repo, C)[B] == "done"  # and nothing started beside it, though C's paths are its own


def test_a_merge_that_conflicts_fails_the_slice_and_merges_nothing(tmp_path, state, monkeypatch):
    # A supervisor-owned entry that doesn't hold the handoff is in every slice's scope, so two lanes
    # with disjoint paths can still collide there.
    shared = "automation/state/notes.md"
    repo = lanes_repo(
        tmp_path,
        {A: f"await:{B}.session;shared:{shared}", B: f"after:{A}=done;shared:{shared}"},
        at(A, 10, "docs/a/", max_files_changed=2),
        at(B, 20, "docs/b/", max_files_changed=2),
        supervisor_owned_paths=[QUEUE, "automation/handoffs/", "automation/state/"],
    )
    outcome = run_lanes_over(repo, [], monkeypatch)

    assert outcome.exit_code == 2
    assert repo.statuses() == {A: "done", B: "failed"}
    report = outcome.reports[-1]
    assert report["reason"].startswith(f"Merging slice {B} onto {MAIN} conflicts in: {shared}. Nothing was merged")
    by_slice = records(state)
    assert repo.head() == judged_head(by_slice[A])  # the branch is where A's integration left it
    record = by_slice[B]
    assert record.integration is not None
    assert (record.integration.method, record.integration.outcome) == (
        lane_recovery.IntegrationMethod.MERGE,
        lane_recovery.IntegrationOutcome.REFUSED,
    )
    assert record.closure is not None and record.closure.reason.startswith("lane_integration_conflict: ")
    assert not run_lanes_merge_worktree(record).exists()
    # The kept worktree is back on its own branch at the judged head, with no merge left in it.
    assert git(record.worktree, "rev-parse", "HEAD") == judged_head(record)
    assert git(record.worktree, "branch", "--show-current") == record.branch
    assert git(record.worktree, "status", "--porcelain") == ""
    assert (
        git(repo.root, "status", "--porcelain", "--untracked-files=no") == "M automation/queue/slices.json"
    )  # the queue it wrote, nothing merged
    assert not is_ancestor(repo, judged_head(record))
    assert report["lane"]["worktree_kept"] is True and report["lane"]["merge_commit"] is None


def test_a_branch_moved_by_a_commit_the_run_didnt_make_is_refused_not_merged(tmp_path, state, monkeypatch):
    repo = lanes_repo(tmp_path, {A: "conflict-main"}, at(A, 10, "docs/a/"))
    outcome = run_lanes_over(repo, [], monkeypatch)

    assert outcome.exit_code == 2
    (report,) = outcome.reports
    assert "while the lane ran, by a commit this run didn't integrate" in report["reason"]
    assert git(repo.root, "log", "-1", "--format=%s") == "meanwhile"  # the person's commit, nothing on top
    record = records(state)[A]
    assert record.closure is not None and record.closure.reason.startswith("supervisor_error: ")
    assert repo.statuses() == {A: "failed"}


def test_a_lane_may_recommend_the_slice_another_lane_is_running(tmp_path, state, monkeypatch):
    repo = lanes_repo(
        tmp_path,
        {A: f"await:{B}.session;next:{B};done", B: f"after:{A}=done;done"},
        at(A, 10, "docs/a/"),
        at(B, 20, "docs/b/"),
        at(C, 30, "docs/c/"),
    )
    outcome = run_lanes_over(repo, [], monkeypatch)
    assert outcome.exit_code == 0, outcome.stderr
    # B was the queue's next slice when A started, as run_next would have run it, so the run goes on.
    assert (outcome.reports[0]["slice_id"], outcome.reports[0]["decision"]) == (A, "continue")
    assert repo.statuses() == {A: "done", B: "done", C: "done"}


def test_the_lane_that_finishes_first_lands_first_whatever_its_priority(tmp_path, state, monkeypatch):
    repo = lanes_repo(
        tmp_path, {A: f"after:{B}=done;done", B: f"await:{A}.session;done"}, at(A, 10, "docs/a/"), at(B, 20, "docs/b/")
    )
    outcome = run_lanes_over(repo, [], monkeypatch)
    assert outcome.exit_code == 0, outcome.stderr
    assert [report["slice_id"] for report in outcome.reports] == [B, A]
    by_slice = records(state)
    assert git(repo.root, "log", "-1", "--format=%P").split() == [judged_head(by_slice[B]), judged_head(by_slice[A])]
    assert [method(by_slice[B]), method(by_slice[A])] == [
        lane_recovery.IntegrationMethod.FAST_FORWARD,
        lane_recovery.IntegrationMethod.MERGE,
    ]


def test_a_failing_integration_validation_undoes_the_merge(tmp_path, state, monkeypatch):
    both = f"test -f docs/a/{A}.md && test -f docs/b/{B}.md"
    repo = lanes_repo(
        tmp_path,
        {A: f"await:{B}.session;done", B: f"after:{A}=done;done"},
        at(A, 10, "docs/a/"),
        at(B, 20, "docs/b/"),
        validations=[f"if {both}; then echo landed broken together; exit 1; fi"],
    )
    outcome = run_lanes_over(repo, [], monkeypatch)

    assert outcome.exit_code == 2
    assert repo.statuses() == {A: "done", B: "failed"}
    by_slice = records(state)
    assert repo.head() == judged_head(by_slice[A])  # B's merge never reached the branch
    assert not is_ancestor(repo, judged_head(by_slice[B]))
    failed = outcome.reports[-1]
    assert failed["slice_id"] == B
    assert " exited with code 1 at merge commit " in failed["reason"]
    assert f"The merge was undone: {MAIN} doesn't contain it." in failed["reason"]
    assert failed["reason"].endswith("Output, from the end:\nlanded broken together")
    record = by_slice[B]
    assert record.integration is not None and record.integration.outcome is lane_recovery.IntegrationOutcome.REFUSED
    assert record.closure is not None and record.closure.reason.startswith("lane_integration_validation: ")
    assert git(record.worktree, "rev-parse", "HEAD") == judged_head(record)
    assert git(record.worktree, "branch", "--show-current") == record.branch


# --- stopping and the budget -------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("stopping", "recorded", "code"),
    [("exit:3", "failed", 3), ("failed", "failed", 0), ("next-other", "done", 0)],
    ids=["the runner failed", "the verdict failed", "stop for review"],
)
def test_a_done_lane_that_finishes_after_another_stopped_the_run_is_still_integrated(
    tmp_path, state, monkeypatch, stopping, recorded, code
):
    repo = lanes_repo(
        tmp_path,
        {A: stopping, B: f"after:{A}={recorded};done"},
        at(A, 10, "docs/a/"),
        at(B, 20, "docs/b/"),
        at(C, 30, "docs/c/"),
    )
    outcome = run_lanes_over(repo, [], monkeypatch)

    assert outcome.exit_code == code  # the stopping lane's code
    assert repo.statuses() == {A: recorded, B: "done", C: "queued"}  # admission closed, so C never started
    assert is_ancestor(repo, judged_head(records(state)[B]))
    assert [report["slice_id"] for report in outcome.reports] == [A, B]
    assert not (repo.snapshots / f"{C}.json").exists()


def test_a_slice_a_running_lane_unblocks_still_runs_after_another_lane_found_nothing_left(tmp_path, state, monkeypatch):
    repo = lanes_repo(
        tmp_path,
        {A: f"after:{B}=done;next:{C};done"},
        at(A, 10, "docs/a/"),
        at(B, 20, "docs/b/"),
        at(C, 30, "docs/c/", depends_on=[A]),
    )
    outcome = run_lanes_over(repo, [], monkeypatch)
    assert outcome.exit_code == 0, outcome.stderr
    # B ended first, while A ran. A, judged with B done, rightly recommends C, which its verdict made eligible.
    assert [(report["slice_id"], report["decision"]) for report in outcome.reports] == [
        (B, "continue"),
        (A, "continue"),
        (C, "stop"),
    ]
    assert repo.statuses() == {A: "done", B: "done", C: "done"}


def test_the_autonomous_budget_limits_how_many_lanes_start(tmp_path, state, monkeypatch):
    repo = lanes_repo(
        tmp_path,
        {A: f"await:{B}.session;done", B: f"await:{A}.session;done"},
        at(A, 10, "docs/a/"),
        at(B, 20, "docs/b/"),
        at(C, 30, "docs/c/"),
        max_lanes=3,
    )
    dry = run_lanes_over(repo, ["--dry-run", "--autonomous-limit", "2"], monkeypatch)
    assert f"would start {A}, {B}\nlanes: held {C} (budget)\n" in dry.stderr

    outcome = run_lanes_over(repo, ["--autonomous-limit", "2"], monkeypatch)
    assert outcome.exit_code == 0, outcome.stderr
    assert repo.statuses() == {A: "done", B: "done", C: "queued"}
    assert [report["decision"] for report in outcome.reports] == ["continue", "stop_for_review"]
    assert outcome.reports[-1]["reason"] == "Consecutive autonomous run limit reached; stop for human review."
    assert "no eligible queued slice" not in outcome.stdout


def test_a_ceiling_flag_lowers_a_queue_that_allows_several_lanes_to_one(tmp_path, state, monkeypatch):
    repo = lanes_repo(tmp_path, {}, at(A, 10, "docs/a/"), at(B, 20, "docs/b/"))
    outcome = run_lanes_over(repo, ["--max-lanes", "1"], monkeypatch)
    assert outcome.exit_code == 0, outcome.stderr
    assert seen(repo, B)[A] == "done"  # one at a time
    assert repo.statuses() == {A: "done", B: "done"}


# --- interrupts and reconcile ------------------------------------------------------------------------


def test_a_stop_signal_stops_every_running_lane_and_records_each_slice_failed(tmp_path, state, monkeypatch):
    repo = lanes_repo(
        tmp_path,
        {A: "sleep", B: f"await:{A}.session;signal:{os.getpid()}"},
        at(A, 10, "docs/a/"),
        at(B, 20, "docs/b/"),
    )
    outcome = run_lanes_over(repo, [], monkeypatch)

    assert outcome.exit_code == 143
    assert repo.statuses() == {A: "failed", B: "failed"}
    for slice_id in (A, B):
        assert f"stop: interrupted. Slice {slice_id}: its runner was stopped, the queue records failed" in outcome.stderr
        record = records(state)[slice_id]
        assert record.closure is not None and record.closure.reason == INTERRUPTED
        assert record.worktree.is_dir()
        assert not group_alive(repo.snapshots / f"{slice_id}.session")
    assert lane_recovery.check_start(json.loads(repo.queue.read_text(encoding="utf-8")), lane_root(state)) is None


def test_an_error_in_one_lane_stops_the_others_before_the_run_stops(tmp_path, state, monkeypatch):
    repo = lanes_repo(tmp_path, {A: "sleep"}, at(A, 10, "docs/a/"), at(B, 20, "docs/b/"))
    original = run_next.JsonQueue.set_status

    def refuse_bs_claim(self, slice_record, status, reason="", handoff_path=None):
        if slice_record["slice_id"] == B and status == "in_progress":
            wait_for_file(repo.snapshots / f"{A}.session")  # A's runner is running
            raise policy.ConfigError("the queue file is read-only")
        return original(self, slice_record, status, reason, handoff_path)

    with monkeypatch.context() as patched:
        patched.setattr(run_next.JsonQueue, "set_status", refuse_bs_claim)
        outcome = run_lanes_over(repo, [], monkeypatch)

    assert outcome.exit_code == 2 and "stop: the queue file is read-only" in outcome.stderr
    assert f"stop: the supervisor failed. Slice {A}: its runner was stopped, the queue records failed" in outcome.stderr
    assert repo.statuses() == {A: "failed", B: "queued"}
    assert not group_alive(repo.snapshots / f"{A}.session")
    assert all(not record.is_open for record in records(state).values())


def test_an_interrupt_during_a_merge_aborts_it_and_leaves_the_slice_for_reconcile(tmp_path, state, monkeypatch):
    repo = lanes_repo(
        tmp_path,
        {A: f"await:{B}.session;done", B: f"after:{A}=done;done"},
        at(A, 10, "docs/a/"),
        at(B, 20, "docs/b/"),
        validations=[f"kill -TERM {os.getpid()}; sleep 60"],
    )
    outcome = run_lanes_over(repo, [], monkeypatch)

    assert outcome.exit_code == 143
    assert f"interrupted while integrating slice {B}. It stays in_progress" in outcome.stderr
    assert repo.statuses() == {A: "done", B: "in_progress"}
    landed = repo.head()
    record = records(state)[B]
    assert record.is_open and record.integration is not None and record.integration.outcome is None
    # The merge was abandoned with its scratch worktree; the lane's own is untouched.
    assert not run_lanes_merge_worktree(record).exists()
    assert git(record.worktree, "rev-parse", "HEAD") == judged_head(record)
    assert git(record.worktree, "branch", "--show-current") == record.branch

    reconciled = run_lanes_over(repo, ["--reconcile"], monkeypatch)
    (item,) = json.loads(reconciled.stdout)["reconcile"]["slices"]
    assert (item["slice_id"], item["queue_status"], item["reason_code"]) == (B, "failed", "supervisor_error")
    assert "started and was never recorded as finished" in item["reason"]
    assert repo.statuses() == {A: "done", B: "failed"} and repo.head() == landed


def controller_pid(repo: Repo) -> Path:
    """Where a process run of ``run_lanes`` writes its pid, for an agent or a validation to kill it."""
    return repo.work / "controller.pid"


def run_lanes_in_a_process(repo: Repo, flags: list[str]) -> subprocess.CompletedProcess[str]:
    """``run_lanes`` in a process of its own, which a test may kill as ``kill -9`` would."""
    argv = ["--queue", QUEUE, "--agent-cmd", repo.agent_command(), *flags]
    code = (
        "import os, sys\nfrom pathlib import Path\nfrom automation.supervisor import run_lanes\n"
        f"Path({str(controller_pid(repo))!r}).write_text(str(os.getpid()))\n"
        f"sys.exit(run_lanes.main({argv!r}, repo_root=Path({str(repo.root)!r})))\n"
    )
    return subprocess.run(
        [sys.executable, "-c", code],
        cwd=REPO_ROOT,
        env=dict(os.environ),
        capture_output=True,
        text=True,
        timeout=600,
        check=False,
    )


def test_reconcile_after_a_kill_mid_merge_fails_the_slice_and_leaves_the_branch_alone(tmp_path, state, monkeypatch):
    repo = lanes_repo(
        tmp_path,
        {A: f"await:{B}.session;done", B: f"after:{A}=done;done"},
        at(A, 10, "docs/a/"),
        at(B, 20, "docs/b/"),
        validations=[f"kill -9 $(cat {(tmp_path / 'case' / 'work').resolve() / 'controller.pid'})"],
    )
    killed = run_lanes_in_a_process(repo, [])
    assert killed.returncode == -9, killed.stderr
    landed = repo.head()
    assert repo.statuses() == {A: "done", B: "in_progress"}
    record = records(state)[B]
    assert record.is_open and record.integration is not None
    assert record.integration.method is lane_recovery.IntegrationMethod.MERGE and record.integration.outcome is None

    assert run_next_over(repo, ["--single-slice"], monkeypatch).stderr.startswith(
        f"stop: queue already has in_progress slice {B}"
    )
    refused = run_lanes_over(repo, [], monkeypatch)
    assert refused.exit_code == 2 and f"in_progress slice {B}; run 'run_lanes --reconcile'" in refused.stderr

    reconciled = run_lanes_over(repo, ["--reconcile"], monkeypatch)
    report = json.loads(reconciled.stdout)
    (item,) = report["reconcile"]["slices"]
    assert (item["slice_id"], item["queue_status"], item["reason_code"]) == (B, "failed", "supervisor_error")
    assert item["worktrees"] == [str(record.worktree)] and record.worktree.is_dir()
    # The scratch worktree the killed merge left holds nothing judged, so reconcile removes it.
    assert report["removed_worktrees"] == [str(run_lanes_merge_worktree(record))]
    assert not run_lanes_merge_worktree(record).exists()
    assert repo.statuses() == {A: "done", B: "failed"}
    assert repo.head() == landed and not is_ancestor(repo, judged_head(record))


class Crash(BaseException):
    """A crash nothing in the supervisor catches, as a power cut or kill -9 would leave it."""


def test_a_kill_with_two_lanes_in_flight_leaves_both_for_reconcile(tmp_path, state, monkeypatch):
    repo = lanes_repo(tmp_path, {}, at(A, 10, "docs/a/"), at(B, 20, "docs/b/"))
    repo.behave({A: f"await:{B}.session;kill9:{controller_pid(repo)}", B: "sleep"})
    try:
        killed = run_lanes_in_a_process(repo, [])
    finally:
        for slice_id in (A, B):  # the runners the killed controller left behind
            with contextlib.suppress(ProcessLookupError, FileNotFoundError):
                os.killpg(int((repo.snapshots / f"{slice_id}.session").read_text(encoding="utf-8")), signal.SIGKILL)
    assert killed.returncode == -9, killed.stderr
    assert repo.statuses() == {A: "in_progress", B: "in_progress"}

    # run_next refuses a queue with two slices in_progress; run_lanes allows it only to say what to do.
    # The uncaught ValueError is how run_next has always refused a queue that breaks its integrity rules.
    with pytest.raises(ValueError, match="at most one slice may be in_progress"):
        run_next_over(repo, [], monkeypatch)
    refused = run_lanes_over(repo, [], monkeypatch)
    assert refused.exit_code == 2 and "run 'run_lanes --reconcile'" in refused.stderr

    reconciled = run_lanes_over(repo, ["--reconcile"], monkeypatch)
    resolved = {item["slice_id"]: item for item in json.loads(reconciled.stdout)["reconcile"]["slices"]}
    assert {slice_id: item["queue_status"] for slice_id, item in resolved.items()} == {A: "failed", B: "failed"}
    assert all("never judged" in item["reason"] for item in resolved.values())
    assert repo.statuses() == {A: "failed", B: "failed"}
    assert all(not record.is_open for record in records(state).values())


def test_reconcile_finishes_a_merged_lane_whose_status_write_was_lost(tmp_path, state, monkeypatch):
    repo = lanes_repo(
        tmp_path,
        {A: f"await:{B}.session;done", B: f"after:{A}=done;done"},
        at(A, 10, "docs/a/"),
        at(B, 20, "docs/b/"),
    )
    original = run_next.JsonQueue.set_status

    def lost_at_bs_done(self, slice_record, status, reason="", handoff_path=None):
        if slice_record["slice_id"] == B and status == "done":
            raise Crash("after B's merge landed, before its status was written")
        return original(self, slice_record, status, reason, handoff_path)

    with monkeypatch.context() as crashing:
        crashing.setattr(run_next.JsonQueue, "set_status", lost_at_bs_done)
        with pytest.raises(Crash):
            run_lanes_over(repo, [], monkeypatch)
    merged = repo.head()
    record = records(state)[B]
    assert record.is_open and record.integration is not None
    assert (record.integration.method, record.integration.outcome) == (
        lane_recovery.IntegrationMethod.MERGE,
        lane_recovery.IntegrationOutcome.LANDED,
    )
    assert git(repo.root, "log", "-1", "--format=%P").split()[1] == judged_head(record)

    reconciled = run_lanes_over(repo, ["--reconcile"], monkeypatch)
    report = json.loads(reconciled.stdout)
    (item,) = report["reconcile"]["slices"]
    assert (item["slice_id"], item["queue_status"]) == (B, "done")
    assert "only the status write was lost" in item["reason"]
    assert report["removed_worktrees"] == [str(record.worktree)]
    assert repo.statuses() == {A: "done", B: "done"} and repo.head() == merged


def test_two_slices_in_progress_without_lane_records_are_refused_by_both_supervisors(tmp_path, state, monkeypatch):
    repo = lanes_repo(tmp_path, {}, at(A, 10, "docs/a/", status="in_progress"), at(B, 20, "docs/b/", status="in_progress"))
    with pytest.raises(ValueError, match="at most one slice may be in_progress"):
        run_next_over(repo, [], monkeypatch)
    refused = run_lanes_over(repo, [], monkeypatch)
    assert refused.exit_code == 2 and f"in_progress slice {A}; run 'run_lanes --reconcile'" in refused.stderr

    reconciled = run_lanes_over(repo, ["--reconcile"], monkeypatch)
    resolved = json.loads(reconciled.stdout)["reconcile"]["slices"]
    assert [(item["slice_id"], item["queue_status"]) for item in resolved] == [(A, "failed"), (B, "failed")]
    assert all("No open attempt record names this slice" in item["reason"] for item in resolved)
