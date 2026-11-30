"""The pure rules of ``run_lanes`` (SPEC-014 RA-LANE-005, RA-LANE-006): output-based tests, no Git, files or processes."""

from __future__ import annotations

import json
from datetime import datetime, timezone
from pathlib import Path

import pytest

from automation.supervisor import lane_recovery, lane_workspace, policy, run_lanes, run_next
from automation.tests.run_lanes_fixtures import queue_document, slice_record

OWNED = ["automation/queue/slices.json", "automation/handoffs/"]


# --- the ceiling -------------------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("policy_max", "requested", "lanes"),
    [(None, None, 1), (1, None, 1), (None, 1, 1), (1, 1, 1), (3, None, 3), (3, 2, 2), (8, 8, 8), (3, 1, 1)],
)
def test_the_ceiling_is_the_queues_lowered_by_the_flag(policy_max, requested, lanes):
    assert run_lanes.resolve_ceiling(policy_max, requested) == run_lanes.Ceiling(lanes)


@pytest.mark.parametrize(("policy_max", "requested"), [(None, 2), (1, 2), (3, 4), (2, 8)])
def test_a_flag_that_would_raise_the_ceiling_is_refused_by_configuration(policy_max, requested):
    refusal = run_lanes.resolve_ceiling(policy_max, requested)
    assert isinstance(refusal, run_lanes.CeilingRefusal)
    assert refusal == run_lanes.CeilingRefusal(refusal.message, 78)
    assert f"--max-lanes {requested} is above the queue's max_lanes of {policy_max or 1}" in refusal.message


@pytest.mark.parametrize("requested", [0, -1])
def test_a_ceiling_below_one_is_a_usage_error(requested):
    refusal = run_lanes.resolve_ceiling(None, requested)
    assert refusal == run_lanes.CeilingRefusal(f"stop: --max-lanes must be at least 1, not {requested}.", 64)


# --- admission ---------------------------------------------------------------------------------------

QUEUES = {
    "priority": queue_document([slice_record("b", 20), slice_record("a", 10)]),
    "a tie keeps queue order": queue_document([slice_record("b", 10), slice_record("a", 10)]),
    "dependencies": queue_document([slice_record("a", 10, depends_on=["b"]), slice_record("b", 20)]),
    "overlapping paths": queue_document(
        [slice_record("a", 10, allowed_paths=["."]), slice_record("b", 20, allowed_paths=["docs/"])]
    ),
    "exclusive first": queue_document([slice_record("a", 10, exclusive=True), slice_record("b", 20)]),
    "a done dependency": queue_document([slice_record("a", 10, status="done"), slice_record("b", 20, depends_on=["a"])]),
    "blocked and deferred skipped": queue_document(
        [slice_record("a", 1, status="blocked"), slice_record("b", 2, status="deferred"), slice_record("c", 3)]
    ),
}


@pytest.mark.parametrize("name", list(QUEUES))
@pytest.mark.parametrize("ceiling", [1, 8])
def test_the_slice_admitted_between_lanes_is_the_one_run_next_selects(name, ceiling):
    queue = QUEUES[name]
    step = run_lanes.admit_step(queue, include_blocked=False, ceiling=ceiling)
    assert step == run_next.select_step(queue, include_blocked=False)
    assert isinstance(step, run_next.Selected)
    assert step.slice_record is policy.find_slice(queue, step.slice_record["slice_id"])


@pytest.mark.parametrize("include_blocked", [False, True])
def test_with_nothing_eligible_admission_prints_what_run_next_prints(include_blocked):
    queue = queue_document(
        [
            slice_record("a", 1, status="blocked", entry_condition="a person", recommended_unblocker="ask"),
            slice_record("b", 2, status="done"),
            slice_record("c", 3, depends_on=["a"]),
        ]
    )
    step = run_lanes.admit_step(queue, include_blocked=include_blocked, ceiling=1)
    assert step == run_next.select_step(queue, include_blocked=include_blocked)
    assert isinstance(step, run_next.NothingEligible)
    assert ("- blocked: a" in step.lines) is include_blocked


def test_nothing_eligible_is_select_steps_own_answer():
    queue = queue_document([slice_record("a", 1, status="done")])
    assert run_next.nothing_eligible(queue, False) == run_next.NothingEligible(("stop: no eligible queued slice found.",))


def test_a_dry_run_names_what_starts_what_is_held_and_the_worst_case_time():
    queue = queue_document([slice_record("a", 10), slice_record("b", 20, allowed_paths=["src/"])], handoff_timeout_seconds=90)
    assert run_lanes.admission_lines(queue, ceiling=1, budget=5) == [
        "lanes: ceiling 1; would start a",
        "lanes: held b (ceiling)",
        "lanes: worst-case session time 90s",
    ]
    assert run_lanes.admission_lines(queue, ceiling=1, budget=1)[1] == "lanes: held b (budget)"
    assert run_lanes.admission_lines(queue, ceiling=2, budget=5) == [
        "lanes: ceiling 2; would start a, b",
        "lanes: worst-case session time 180s",
    ]


def test_a_dry_run_names_the_lane_a_held_slice_waits_on():
    overlapping = queue_document([slice_record("a", 10), slice_record("b", 20)])
    assert run_lanes.admission_lines(overlapping, ceiling=2, budget=5)[1] == "lanes: held b (overlap by a)"
    exclusive = queue_document([slice_record("a", 10, exclusive=True), slice_record("b", 20, allowed_paths=["src/"])])
    assert run_lanes.admission_lines(exclusive, ceiling=2, budget=5)[1] == "lanes: held b (exclusive by a)"


def test_a_dry_run_with_nothing_eligible_starts_nothing():
    queue = queue_document([slice_record("a", 10, status="done")])
    assert run_lanes.admission_lines(queue, ceiling=1, budget=2) == [
        "lanes: ceiling 1; would start nothing",
        "lanes: worst-case session time 0s",
    ]


# --- refusals ----------------------------------------------------------------------------------------


@pytest.mark.parametrize("dirty", [[], ["automation/queue/slices.json"], ["automation/handoffs/x.json"]])
def test_a_worktree_dirty_only_where_the_supervisor_writes_is_allowed(dirty):
    assert run_lanes.dirty_refusal(dirty, OWNED) is None


def test_any_other_dirty_path_is_refused_even_inside_the_slices_scope():
    message = run_lanes.dirty_refusal(["automation/queue/slices.json", "docs/b.md", "docs/a.md"], OWNED)
    assert message is not None
    assert message.endswith("Commit or stash them first:\n- docs/a.md\n- docs/b.md")


def test_an_attempt_id_is_the_timestamp_token_and_a_random_token():
    assert run_lanes.new_attempt_id("20261127T000000Z", "0a1b2c3d") == "20261127T000000Z-0a1b2c3d"
    with pytest.raises(lane_workspace.LaneRefused):
        run_lanes.new_attempt_id("20261127T000000Z", "../x")


@pytest.mark.parametrize(
    ("error", "code"),
    [(KeyboardInterrupt(), 130), (lane_recovery.Terminated(15), 143), (lane_recovery.Terminated(1), 129)],
)
def test_an_interrupt_exits_with_128_plus_the_signal(error, code):
    assert run_lanes.interrupted_exit_code(error) == code


# --- the command line --------------------------------------------------------------------------------


def options(parser) -> set[str]:
    return {option for action in parser._actions for option in action.option_strings}


def test_run_lanes_takes_every_run_next_flag_and_the_lane_flags():
    lane_flags = {"--max-lanes", "--reconcile", "--recover", "--keep-proof-files"}
    assert options(run_lanes.build_parser()) == options(run_next.build_parser()) | lane_flags


def test_run_nexts_command_line_is_unchanged():
    assert not {"--max-lanes", "--reconcile", "--recover", "--keep-proof-files"} & options(run_next.build_parser())
    defaults = run_lanes.parse_args([])
    assert defaults.max_lanes is None and defaults.reconcile is False and defaults.keep_proof_files is False


def test_run_nexts_own_workspace_changes_nothing(tmp_path):
    """The seam's defaults: run_next's repository, its selection, no extra refusal, the report as built."""
    workspace = run_next.Workspace(tmp_path)
    queue = QUEUES["priority"]
    assert workspace.entry_point == "run_next"
    assert workspace.launch is run_next.launch_in_place
    assert workspace.proof_root is None
    assert workspace.select(queue, False) == run_next.select_step(queue, False)
    assert workspace.refusal(slice_record("a", 1), ["src/x"], queue["policy"]) is None
    assert workspace.root(slice_record("a", 1), "20261127T000000Z") == tmp_path
    assert workspace.prepare(queue["policy"], tmp_path / "h.json", ["x"]) == ["x"]
    assert workspace.judging_queue(queue) is queue
    assert workspace.settle("done", "0" * 40, "h.json") is None
    report = {"slice_id": "a"}
    assert workspace.report(report) is report


# --- several lanes (RA-LANE-006) ---------------------------------------------------------------------


@pytest.mark.parametrize(("max_lanes", "validations"), [(None, []), (1, []), (2, ["make test"]), (8, ["a", "b"])])
def test_a_queue_is_not_refused_with_one_lane_or_with_integration_validations(max_lanes, validations):
    assert run_lanes.integration_refusal(max_lanes, validations) is None


@pytest.mark.parametrize("max_lanes", [2, 8])
def test_a_queue_that_allows_several_lanes_without_integration_validations_is_refused(max_lanes):
    message = run_lanes.integration_refusal(max_lanes, [])
    assert message is not None
    assert message.startswith(
        f"stop: the queue's policy.max_lanes is {max_lanes}, and its policy.integration_validations is empty."
    )


@pytest.mark.parametrize(("limit", "started", "budget"), [(5, 0, 5), (5, 4, 1), (5, 5, 0), (1, 3, 0)])
def test_every_lane_started_spends_the_autonomous_budget(limit, started, budget):
    assert run_lanes.lane_budget(limit, started) == budget


@pytest.mark.parametrize(("stops", "code"), [([], 0), ([0], 0), ([0, 2], 2), ([3, 2], 3), ([0, 0], 0), ([2, 0, 3], 2)])
def test_the_runs_exit_code_is_the_first_non_zero_code_of_the_lanes_that_stopped_it(stops, code):
    assert run_lanes.run_exit_code(stops) == code


BASE, MOVED = "a" * 40, "b" * 40
REF = "refs/heads/main"


OWN = "c" * 40  # where this run's last integration left the branch


def plan(*, branch=REF, head=BASE, integrated_head=None):
    return run_lanes.plan_integration(
        integration_ref=REF, branch=branch, head=head, base_sha=BASE, integrated_head=integrated_head
    )


@pytest.mark.parametrize("integrated_head", [None, BASE, OWN])
def test_a_branch_where_the_lane_started_is_fast_forwarded(integrated_head):
    assert plan(integrated_head=integrated_head) == run_lanes.FastForward()


def test_a_branch_this_runs_own_integration_moved_is_merged_onto_where_it_is_now():
    assert plan(head=OWN, integrated_head=OWN) == run_lanes.MergeOnto(OWN)


@pytest.mark.parametrize("integrated_head", [None, OWN], ids=["no integration yet", "after another"])
def test_a_branch_something_else_moved_is_refused_not_merged(integrated_head):
    assert plan(head=MOVED, integrated_head=integrated_head) == run_lanes.IntegrationRefused(
        f"{REF} moved from {BASE} to {MOVED} while the lane ran, by a commit this run didn't integrate, "
        "and the supervisor merges only onto its own integrations"
    )


@pytest.mark.parametrize("head", [BASE, MOVED])
@pytest.mark.parametrize("branch", [None, "refs/heads/elsewhere"])
def test_a_repository_no_longer_on_the_branch_is_refused(branch, head):
    assert plan(branch=branch, head=head, integrated_head=MOVED) == run_lanes.IntegrationRefused(
        f"the repository is no longer on {REF}"
    )


def test_a_head_git_cant_read_is_refused():
    assert plan(head=None, integrated_head=OWN) == run_lanes.IntegrationRefused(f"Git couldn't read where {REF} is")


def test_the_merge_commit_names_the_slice_and_lane_and_carries_no_trailer():
    message = run_lanes.merge_message("a-slice", "20261127T000000Z-0a1b2c3d")
    assert message == "Merge slice a-slice from lane 20261127T000000Z-0a1b2c3d"
    assert "\n" not in message


def test_a_merge_that_leaves_unmerged_paths_is_a_conflict():
    failure = run_lanes.merge_failure("s", REF, ["docs/a.md", "docs/b.md"], "CONFLICT", Path("/lanes/x"))
    assert failure == run_next.Failure(
        f"Merging slice s onto {REF} conflicts in: docs/a.md, docs/b.md. Nothing was merged; its worktree is kept at /lanes/x.",
        "lane_integration_conflict",
        2,
    )


def test_a_merge_git_refuses_for_another_reason_is_a_supervisor_error():
    failure = run_lanes.merge_failure("s", REF, [], "fatal: unable to auto-detect email address\n", Path("/lanes/x"))
    assert (failure.code, failure.exit_code) == ("supervisor_error", 2)
    assert failure.reason == (
        "Supervisor error integrating slice s: git merge failed: fatal: unable to auto-detect email address. "
        "Its worktree is kept at /lanes/x."
    )


@pytest.mark.parametrize(
    ("kind", "exit_code", "detail"),
    [
        (lane_workspace.SetupFailureKind.EXITED, 1, "'make test' exited with code 1"),
        (lane_workspace.SetupFailureKind.TIMED_OUT, None, "'make test' timed out"),
        (lane_workspace.SetupFailureKind.NOT_STARTED, None, "'make test' could not start"),
    ],
)
def test_a_failed_integration_validation_says_which_and_that_the_merge_was_undone(kind, exit_code, detail):
    failed = lane_workspace.LaneSetupFailed("make test", kind, exit_code, "1 failed\n")
    failure = run_lanes.validation_failure("s", failed, MOVED, REF, Path("/lanes/x"))
    assert failure == run_next.Failure(
        f"Integration validation {detail} at merge commit {MOVED} of slice s. The merge was undone: {REF} doesn't "
        "contain it. Its worktree is kept at /lanes/x.\nOutput, from the end:\n1 failed",
        "lane_integration_validation",
        2,
    )


def test_a_silent_failed_integration_validation_adds_no_output():
    failed = lane_workspace.LaneSetupFailed("false", lane_workspace.SetupFailureKind.EXITED, 1, "")
    assert run_lanes.validation_failure("s", failed, MOVED, REF, Path("/x")).reason.endswith("kept at /x.")


def test_a_lane_kept_from_an_earlier_slice_is_named_in_the_refusal():
    kept = lane_workspace.LaneWorktree(path=Path("/lanes/old"), branch="boundroom/lane/a/old", head=BASE)
    assert run_lanes.kept_refusal([]) is None
    assert run_lanes.kept_refusal([kept]) == (
        "stop: a lane worktree is kept at /lanes/old (branch boundroom/lane/a/old) from an earlier slice. "
        "Recover its work, then remove it with 'git worktree remove' and delete its branch."
    )
    detached = lane_workspace.LaneWorktree(path=Path("/lanes/old"), branch="", head=BASE)
    assert "(branch none)" in (run_lanes.kept_refusal([detached]) or "")


def attempt(slice_id: str) -> lane_recovery.AttemptRecord:
    return lane_recovery.new_attempt(
        slice_id=slice_id,
        attempt_id=f"20261127T000000Z-{slice_id}",
        run_id="run",
        base_sha=BASE,
        lane_root=Path("/lanes"),
        integration_ref=REF,
        now=datetime(2026, 11, 27, tzinfo=timezone.utc),
    )


def test_only_open_attempt_records_let_their_slices_be_in_progress_together():
    closed = lane_recovery.closed(attempt("b"), "failed", "it failed", datetime(2026, 11, 27, tzinfo=timezone.utc))
    unreadable = lane_recovery.UnreadableAttempt(Path("/lanes/.attempts/c.json"), "not JSON")
    assert lane_recovery.open_slice_ids([attempt("a"), closed, unreadable]) == frozenset({"a"})


@pytest.mark.parametrize(("open_ids", "refused"), [(("a", "b"), False), (("a",), True)])
def test_a_queue_with_two_slices_in_progress_loads_only_if_both_have_open_records(tmp_path, open_ids, refused):
    queue_path = tmp_path / "slices.json"
    queue_path.write_text(
        json.dumps(queue_document([slice_record("a", 1, status="in_progress"), slice_record("b", 2, status="in_progress")]))
    )
    loaded = [attempt(slice_id) for slice_id in open_ids]
    if refused:
        with pytest.raises(ValueError, match="at most one slice may be in_progress, unless each is a lane attempt's"):
            lane_recovery.load_queue(queue_path, tmp_path, loaded)
    else:
        assert [item["status"] for item in lane_recovery.load_queue(queue_path, tmp_path, loaded)["slices"]] == [
            "in_progress"
        ] * 2


def test_an_interrupt_fails_every_attempt_in_flight_but_those_already_integrating():
    now = datetime(2026, 11, 27, tzinfo=timezone.utc)
    claimed, judged = attempt("a"), lane_recovery.judged(attempt("b"), BASE, "failed", now)
    merging = lane_recovery.integration_started(
        lane_recovery.judged(attempt("c"), BASE, "done", now), lane_recovery.IntegrationMethod.MERGE, now
    )
    assert run_lanes.interrupt_plan([claimed, merging, judged]) == ([claimed, judged], [merging])
    assert run_lanes.interrupt_plan([]) == ([], [])


def test_a_lane_is_judged_with_the_other_running_lanes_not_yet_started():
    queue = queue_document(
        [
            slice_record("a", 1, status="in_progress"),
            slice_record("b", 2, status="in_progress"),
            slice_record("c", 3, status="done"),
        ]
    )
    view = run_lanes.judging_view(queue, {"b"})
    assert [item["status"] for item in view["slices"]] == ["in_progress", "queued", "done"]
    assert [item["status"] for item in queue["slices"]] == ["in_progress", "in_progress", "done"]  # unchanged
    assert view["policy"] is queue["policy"]


def test_a_merge_is_made_in_a_scratch_worktree_beside_the_lanes():
    assert run_lanes.merge_worktree(Path("/lanes/20261127T000000Z-0a1b2c3d")) == Path("/lanes/20261127T000000Z-0a1b2c3d.merge")
