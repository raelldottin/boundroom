"""run_lanes's own rules for lane plans (SPEC-014 RA-LANE-007), by their outputs: worst-case session time, the
ceiling slice admission sees, refusals and failure messages, symbolic links along planned paths, children's
records and evidence.
"""

from __future__ import annotations

from datetime import datetime, timezone
from pathlib import Path

import pytest

from automation.supervisor import lane_plan, lane_recovery, lane_workspace, run_lanes, run_next

SHA = "0123456789abcdef0123456789abcdef01234567"
NOW = datetime(2026, 11, 28, tzinfo=timezone.utc)
WORKTREE = Path("/lanes/a")


def queue_with(*slices: dict, timeout: int = 100) -> dict:
    return {"policy": {"handoff_timeout_seconds": timeout}, "slices": list(slices)}


def ready(slice_id: str, directory: str, **fields) -> dict:
    return {"slice_id": slice_id, "status": "queued", "priority": 1, "allowed_paths": [directory], "depends_on": []} | fields


def test_a_delegating_slices_worst_case_adds_every_child_and_one_revision():
    delegation = lane_plan.Delegation(max_children=3, max_lanes=2, child_timeout_seconds=50)
    assert run_lanes.session_time(100, None) == 100
    assert run_lanes.session_time(100, delegation) == 100 + 3 * 50 + 100


def test_a_dry_run_counts_a_delegating_slices_children_in_the_worst_case():
    queue = queue_with(
        ready("a", "docs/a/", delegation={"max_children": 2, "max_lanes": 1, "child_timeout_seconds": 30}),
        ready("b", "docs/b/"),
    )
    assert run_lanes.admission_lines(queue, ceiling=2, budget=5) == [
        "lanes: ceiling 2; would start a, b",
        "lanes: worst-case session time 360s",
    ]


@pytest.mark.parametrize(
    ("ceiling", "occupancies", "seen"), [(4, [1, 1], 4), (4, [3, 1], 2), (2, [2], 1), (2, [5], 1), (3, [], 3)]
)
def test_slice_admission_sees_the_ceiling_less_the_slots_children_take_beyond_their_parent(ceiling, occupancies, seen):
    assert lane_plan.slice_ceiling(ceiling, occupancies) == seen


def test_a_queue_that_gives_delegation_must_name_its_integration_validations():
    slices = [{"slice_id": "a"}, {"slice_id": "b", "delegation": {}}, {"slice_id": "c", "delegation": {}}]
    assert run_lanes.delegation_refusal(slices, []) == (
        "stop: the queue gives delegation to b, c, and its policy.integration_validations is empty. Children that pass "
        "alone can land broken together, and nothing else runs the slice's validations at the commit that lands, so a "
        "queue with delegation must name the validations to run there, such as its test suite."
    )
    assert run_lanes.delegation_refusal(slices, ["make test"]) is None
    assert run_lanes.delegation_refusal([{"slice_id": "a"}], []) is None


def test_a_child_that_left_changes_uncommitted_fails_with_lane_uncommitted_changes():
    assert run_lanes.uncommitted_failure("Child lane P.a", ["x", "y"], WORKTREE) == run_next.Failure(
        "Child lane P.a left uncommitted changes, which integration would drop: x, y. Its worktree is kept at /lanes/a.",
        "lane_uncommitted_changes",
        2,
    )


def test_an_integration_validation_failing_at_the_final_head_names_it_and_its_output():
    failed = lane_workspace.LaneSetupFailed("make test", lane_workspace.SetupFailureKind.EXITED, 1, "boom\n")
    assert run_lanes.final_check_failure("P", failed, SHA, "refs/heads/main", WORKTREE) == run_next.Failure(
        f"Integration validation 'make test' exited with code 1 at {SHA}, the final head of slice P's child lanes. "
        "refs/heads/main wasn't moved. Its worktree is kept at /lanes/a.\nOutput, from the end:\nboom",
        "lane_integration_validation",
        2,
    )


def test_a_refused_plan_fails_with_lane_plan_invalid_and_every_problem():
    assert run_lanes.plan_failure("P", lane_plan.PlanRefusal(("one", "two"))) == run_next.Failure(
        "The lane plan for slice P breaks the plan rules, so no child ran:\n- one\n- two", "lane_plan_invalid", 2
    )


def test_a_childs_merge_commit_names_the_child_and_carries_no_trailer():
    assert run_lanes.child_merge_message("P", "lexer", "t-x-lexer") == "Merge child lexer of slice P from lane t-x-lexer"


def test_a_planned_path_that_reaches_a_symbolic_link_is_found(tmp_path):
    (tmp_path / "src/real").mkdir(parents=True)
    (tmp_path / "src/link").symlink_to(tmp_path / "elsewhere")
    raw = {
        "children": [
            {"allowed_paths": ["src/link/deeper/", "src/real/", "src/missing/", "../escape", 7]},
            "not a child",
            {"allowed_paths": "src/link"},
        ]
    }
    assert run_lanes.symlinked_plan_paths(tmp_path, raw) == frozenset({"src/link/deeper/"})
    assert run_lanes.symlinked_plan_paths(tmp_path, "not a plan") == frozenset()


def family(root: Path, *children: str) -> list[lane_recovery.AttemptRecord]:
    owner = lane_recovery.new_attempt(
        slice_id="P", attempt_id="p1", run_id="r", base_sha=SHA, lane_root=root, integration_ref="refs/heads/main", now=NOW
    )
    made = [
        lane_recovery.new_child_attempt(
            parent=owner, child_id=child_id, attempt_id=f"p1-{child_id}", base_sha=SHA, lane_root=root, now=NOW
        )
        for child_id in children
    ]
    return [owner, *made]


def test_the_children_of_one_parent_attempt_by_attempt_id():
    found = run_lanes.children_of(family(Path("/lanes/root"), "b", "a"), "p1")
    assert [record.attempt_id for record in found] == ["p1-a", "p1-b"]
    assert run_lanes.children_of(family(Path("/lanes/root"), "a"), "other") == []


def test_a_child_not_judged_done_keeps_its_worktree(tmp_path):
    (_, child) = family(tmp_path, "a")
    child.worktree.mkdir()
    assert run_lanes.remove_child_worktree(tmp_path, child, tmp_path / "handoffs", {}) is False
    assert child.worktree.is_dir()


def handoff_in(tmp_path: Path) -> tuple[Path, Path, Path]:
    repo, lane = tmp_path / "repo", tmp_path / "lane"
    handoff = lane / "automation/handoffs/t-P.json"
    handoff.parent.mkdir(parents=True)
    handoff.write_text('{"plan": 1}', encoding="utf-8")
    return repo, lane, handoff


def test_a_parent_sessions_handoff_is_kept_beside_where_run_next_leaves_handoffs(tmp_path):
    repo, lane, handoff = handoff_in(tmp_path)
    run_lanes.keep_evidence(repo, lane, handoff, ".plan-1")
    assert (repo / "automation/handoffs/t-P.plan-1.json").read_text(encoding="utf-8") == '{"plan": 1}'


def test_kept_evidence_is_never_written_over(tmp_path):
    repo, lane, handoff = handoff_in(tmp_path)
    run_lanes.keep_evidence(repo, lane, handoff, ".plan-1")
    handoff.write_text('{"plan": 2}', encoding="utf-8")
    run_lanes.keep_evidence(repo, lane, handoff, ".plan-1")
    assert (repo / "automation/handoffs/t-P.plan-1.json").read_text(encoding="utf-8") == '{"plan": 1}'


def test_a_symbolic_link_is_never_kept_as_evidence(tmp_path):
    repo, lane, handoff = handoff_in(tmp_path)
    link = lane / "automation/handoffs/t-Q.json"
    link.symlink_to(handoff)
    run_lanes.keep_evidence(repo, lane, link, ".plan-1")
    assert not (repo / "automation/handoffs/t-Q.plan-1.json").exists()


def test_a_done_slice_that_once_delegated_doesnt_need_integration_validations():
    assert run_lanes.delegation_refusal([{"slice_id": "a", "status": "done", "delegation": {}}], []) is None


def test_a_queue_with_a_delegating_slice_that_requires_manual_proofs_is_refused():
    # No session runs at a delegating parent's final head, so its manual proofs could never name it.
    slices = [
        {"slice_id": "a", "delegation": {}, "manual_proof": ["screenshot"]},
        {"slice_id": "b", "delegation": {}, "manual_proof": []},
        {"slice_id": "c", "manual_proof": ["screenshot"]},
        {"slice_id": "d", "status": "done", "delegation": {}, "manual_proof": ["screenshot"]},
        {"slice_id": "e", "delegation": {}, "manual_proof": ["device"], "required_proof_level": "device-verified"},
    ]
    assert run_lanes.manual_proof_refusal(slices) == (
        "stop: the queue gives delegation to a, e, which also requires manual_proof. A manual proof names the commit it "
        "verified, and no session runs at a delegating slice's final head to make one, so its final check would always "
        "fail after its children ran. Remove delegation or manual_proof from the slice."
    )
    assert run_lanes.manual_proof_refusal(slices[1:4]) is None
    # A required proof level alone is no refusal: the final check takes the lowest level the children reached.
    assert run_lanes.manual_proof_refusal([{"slice_id": "f", "delegation": {}, "required_proof_level": "flow-verified"}]) is None


def test_a_childs_handoff_is_written_beside_its_worktree_and_kept_under_its_own_name(tmp_path):
    directory = run_lanes.child_handoff_dir(tmp_path, "t-x-lexer")
    assert directory == tmp_path / "t-x-lexer.handoff"
    directory.mkdir()
    (directory / "t-P-lexer.json").write_text("{}", encoding="utf-8")
    run_lanes.keep_child_handoff(directory / "t-P-lexer.json", tmp_path / "repo/automation/handoffs")
    assert (tmp_path / "repo/automation/handoffs/t-P-lexer.json").read_text(encoding="utf-8") == "{}"
