"""Child lanes' attempt records (SPEC-014 RA-LANE-007): what they hold, and that they never decide their slice.

A child's record names its parent's attempt and lands on its parent's lane branch. Reconcile and an
interrupt close it with its parent's slice; only the slice's own record, judged by the supervisor's
final check, can make the slice ``done``.
"""

from __future__ import annotations

import json
import os
import subprocess
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

import pytest

from automation.supervisor import lane_recovery as lr
from automation.supervisor import run_lanes

SHA = "0123456789abcdef0123456789abcdef01234567"
HEAD = "89abcdef0123456789abcdef0123456789abcdef"
CHILD_HEAD = "fedcba9876543210fedcba9876543210fedcba98"
ROOT = Path("/state/boundroom/lanes/0123456789abcdef")
NOW = datetime(2026, 11, 28, 9, 0, 0, tzinfo=timezone.utc)
LATER = NOW + timedelta(minutes=5)


def parent(attempt_id: str = "p1") -> lr.AttemptRecord:
    return lr.new_attempt(
        slice_id="S",
        attempt_id=attempt_id,
        run_id="run-1",
        base_sha=SHA,
        lane_root=ROOT,
        integration_ref="refs/heads/main",
        now=NOW,
    )


def child(child_id: str = "lexer", of: lr.AttemptRecord | None = None) -> lr.AttemptRecord:
    owner = of or parent()
    return lr.new_child_attempt(
        parent=owner, child_id=child_id, attempt_id=f"{owner.attempt_id}-{child_id}", base_sha=SHA, lane_root=ROOT, now=NOW
    )


def facts(record: lr.AttemptRecord, landed: bool | None = None) -> lr.AttemptFacts:
    return lr.AttemptFacts(record=record, worktree_exists=True, judged_head_landed=landed)


def queue(**statuses: str) -> dict[str, Any]:
    return {"slices": [{"slice_id": slice_id, "status": status} for slice_id, status in statuses.items()]}


def test_a_child_record_lands_on_its_parents_lane_branch_and_names_its_parent():
    record = child()
    assert (record.slice_id, record.attempt_id, record.child_id, record.parent_attempt_id) == ("S", "p1-lexer", "lexer", "p1")
    assert record.integration_ref == "refs/heads/boundroom/lane/S/p1"
    assert record.branch == "boundroom/lane/S/p1-lexer" and record.worktree == ROOT / "p1-lexer"
    assert record.is_child and not parent().is_child


def test_a_child_cant_have_children():
    with pytest.raises(lr.AttemptRecordError, match="a child can't have children"):
        child("deeper", of=child())


def test_a_child_record_has_its_own_format_and_reads_back_as_written():
    record = lr.closed(lr.judged(child(), CHILD_HEAD, "done", LATER), "done", "Child lane lexer: done.", LATER)
    data = lr.to_json(record)
    assert data["format"] == lr.CHILD_RECORD_FORMAT
    assert (data["parent_attempt_id"], data["child_id"]) == ("p1", "lexer")
    assert lr.from_json(json.loads(json.dumps(data))) == record
    # A slice's own record is written as it always was.
    assert "parent_attempt_id" not in lr.to_json(parent()) and lr.to_json(parent())["format"] == lr.RECORD_FORMAT


def test_a_child_record_without_its_parent_is_unreadable():
    data = lr.to_json(child())
    del data["parent_attempt_id"]
    with pytest.raises(lr.AttemptRecordError, match="parent_attempt_id"):
        lr.from_json(data)


def test_reconcile_marks_a_parent_done_only_on_its_own_judged_head_and_closes_its_children_with_it():
    landed_parent = lr.integration_finished(
        lr.integration_started(lr.judged(parent(), HEAD, "done", LATER), lr.IntegrationMethod.FAST_FORWARD, LATER),
        lr.IntegrationOutcome.LANDED,
        LATER,
    )
    done_child = lr.judged(child(), CHILD_HEAD, "done", LATER)
    plan = lr.decide_reconcile(queue(S="in_progress"), [facts(landed_parent, landed=True), facts(done_child)], [])
    (resolution,) = plan.slices
    assert (resolution.queue_status, resolution.attempt_ids) == ("done", ("p1",))
    closures = {item.attempt_id: item for item in plan.closures}
    assert closures["p1-lexer"].queue_status == "done"
    assert closures["p1-lexer"].reason.startswith(
        "Child lane lexer of attempt p1; its slice: The supervisor judged attempt p1 done"
    )


def test_a_childs_landed_head_never_makes_an_unjudged_parent_done():
    done_child = lr.integration_finished(
        lr.integration_started(lr.judged(child(), CHILD_HEAD, "done", LATER), lr.IntegrationMethod.FAST_FORWARD, LATER),
        lr.IntegrationOutcome.LANDED,
        LATER,
    )
    plan = lr.decide_reconcile(queue(S="in_progress"), [facts(parent()), facts(done_child, landed=True)], [])
    (resolution,) = plan.slices
    assert (resolution.queue_status, resolution.reason_code) == ("failed", "supervisor_error")
    assert "never judged attempt p1" in resolution.reason
    closures = {item.attempt_id: item.queue_status for item in plan.closures}
    assert closures == {"p1": "failed", "p1-lexer": "failed"}


def test_a_child_record_alone_leaves_its_slices_outcome_unknown():
    plan = lr.decide_reconcile(queue(S="in_progress"), [facts(lr.judged(child(), CHILD_HEAD, "done", LATER), landed=True)], [])
    (resolution,) = plan.slices
    assert resolution.queue_status == "failed" and "No open attempt record names this slice" in resolution.reason


def test_a_child_record_of_a_slice_already_resolved_is_closed_with_the_queues_status():
    plan = lr.decide_reconcile(queue(S="done"), [facts(child())], [])
    assert plan.slices == ()
    (closure,) = plan.closures
    assert (closure.attempt_id, closure.queue_status) == ("p1-lexer", "done")


def test_whether_a_childs_head_landed_is_never_a_fact_reconcile_uses(tmp_path):
    env = {"PATH": os.environ["PATH"], "GIT_CONFIG_GLOBAL": os.devnull, "GIT_CONFIG_NOSYSTEM": "1"}
    env |= {
        "GIT_AUTHOR_NAME": "t",
        "GIT_AUTHOR_EMAIL": "t@e.invalid",
        "GIT_COMMITTER_NAME": "t",
        "GIT_COMMITTER_EMAIL": "t@e.invalid",
    }
    for args in (["init", "-q", "-b", "main"], ["commit", "-q", "--allow-empty", "-m", "c"], ["branch", "boundroom/lane/S/p1"]):
        subprocess.run(["git", *args], cwd=tmp_path, env=env, check=True)
    head = subprocess.run(
        ["git", "rev-parse", "HEAD"], cwd=tmp_path, env=env, check=True, capture_output=True, text=True
    ).stdout.strip()
    # The child's judged head is on its parent's lane branch, and Git confirms a slice record's judged head.
    landed_child, landed_parent = lr.gather_facts(
        tmp_path, [lr.judged(child(), head, "done", LATER), lr.judged(parent("main-attempt"), head, "done", LATER)], env
    )
    assert landed_child.judged_head_landed is None
    assert landed_parent.judged_head_landed is True


def test_an_interrupt_fails_an_integrating_child_and_leaves_an_integrating_parent_for_reconcile():
    integrating_child = lr.integration_started(lr.judged(child(), CHILD_HEAD, "done", LATER), lr.IntegrationMethod.MERGE, LATER)
    integrating_parent = lr.integration_started(lr.judged(parent(), HEAD, "done", LATER), lr.IntegrationMethod.MERGE, LATER)
    to_fail, integrating = run_lanes.interrupt_plan([integrating_parent, integrating_child])
    assert (to_fail, integrating) == ([integrating_child], [integrating_parent])


def write_queue(path: Path, status: str) -> None:
    path.write_text(
        json.dumps(
            {
                "version": 1,
                "policy": {
                    "consecutive_autonomous_limit": 3,
                    "handoff_timeout_seconds": 60,
                    "agent_command_template": "",
                    "supervisor_owned_paths": ["queue.json"],
                },
                "slices": [
                    {
                        "slice_id": "S",
                        "title": "S",
                        "status": status,
                        "priority": 1,
                        "domain": "d",
                        "allowed_paths": ["src/"],
                        "required_validations": [],
                        "depends_on": [],
                        "max_files_changed": 1,
                        "notes": "",
                    }
                ],
            }
        ),
        encoding="utf-8",
    )


def test_an_interrupted_parent_fails_and_its_children_close_with_it(tmp_path):
    root = tmp_path / "lanes"
    queue_path = tmp_path / "queue.json"
    write_queue(queue_path, "in_progress")
    owner = lr.new_attempt(
        slice_id="S", attempt_id="p1", run_id="run-1", base_sha=SHA, lane_root=root, integration_ref="refs/heads/main", now=NOW
    )
    kid = lr.new_child_attempt(parent=owner, child_id="lexer", attempt_id="p1-lexer", base_sha=SHA, lane_root=root, now=NOW)
    for record in (owner, kid):
        lr.write_record(root, record, new=True)

    lr.record_interrupted_attempts(queue_path, root, [owner, kid], LATER)

    assert json.loads(queue_path.read_text(encoding="utf-8"))["slices"][0]["status"] == "failed"
    loaded = {item.attempt_id: item for item in lr.read_records(root) if isinstance(item, lr.AttemptRecord)}
    assert loaded["p1"].closure is not None and loaded["p1"].closure.queue_status == "failed"
    assert loaded["p1-lexer"].closure is not None and loaded["p1-lexer"].closure.queue_status == "failed"


def test_a_child_of_a_parent_left_integrating_stays_open_for_reconcile(tmp_path):
    root = tmp_path / "lanes"
    queue_path = tmp_path / "queue.json"
    write_queue(queue_path, "in_progress")
    owner = lr.new_attempt(
        slice_id="S", attempt_id="p1", run_id="run-1", base_sha=SHA, lane_root=root, integration_ref="refs/heads/main", now=NOW
    )
    kid = lr.new_child_attempt(parent=owner, child_id="lexer", attempt_id="p1-lexer", base_sha=SHA, lane_root=root, now=NOW)
    for record in (owner, kid):
        lr.write_record(root, record, new=True)

    lr.record_interrupted_attempts(queue_path, root, [kid], LATER)  # the parent is integrating, so it isn't passed

    assert json.loads(queue_path.read_text(encoding="utf-8"))["slices"][0]["status"] == "in_progress"
    assert all(item.is_open for item in lr.read_records(root) if isinstance(item, lr.AttemptRecord))
