"""A delegating slice's manual proofs (owner decision 4 on #323): one session for the parent, at the final head.

Once every child has landed on the parent's lane branch, a runner session for the parent runs in its worktree,
with the parent's lane profile (no push), to make the slice's manual proofs. Its handoff's proofs go to the
parent's final check, which checks them as for any slice. The session is charged to the run's budget when the plan
is accepted. A slice without manual proofs gets no such session.

Real Git, a real queue and lane root; the scripted agent is the only stand-in.
"""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest

from automation.tests.run_lanes_fixtures import (
    Repo,
    git,
    isolate_environment,
    make_repo,
    queue_document,
    run_lanes_over,
    slice_record,
)

P = "parent"
LEXER = {
    "child_id": "lexer",
    "objective": "Do the part.",
    "allowed_paths": ["src/lexer/"],
    "depends_on": [],
    "max_files_changed": 1,
    "required_validations": [],
}


@pytest.fixture
def state(tmp_path, monkeypatch) -> Path:
    path = tmp_path / "state"
    isolate_environment(monkeypatch, path)
    return path.resolve()


def proving_repo(tmp_path: Path, behaviours: dict[str, Any], *, manual_proof=("screenshot",), limit: int = 5) -> Repo:
    record = slice_record(P, 10, allowed_paths=["src/"], max_files_changed=4, manual_proof=list(manual_proof))
    record["delegation"] = {"max_children": 2, "max_lanes": 1, "child_timeout_seconds": 600}
    document = queue_document(
        [record], handoff_timeout_seconds=600, integration_validations=["true"], consecutive_autonomous_limit=limit
    )
    # Proofs are files the slice makes, not code it commits, so this repository ignores them.
    repo = make_repo(
        tmp_path / "case", document, extra_files={".gitignore": "automation/handoffs/\n*.marker\nautomation/proofs/\n"}
    )
    repo.delegation = True
    repo.behave(behaviours)
    return repo


def ran(repo: Repo, key: str) -> bool:
    return (repo.snapshots / f"{key}.session").exists()


def test_the_proof_session_makes_the_proofs_at_the_final_head_and_the_parent_lands(tmp_path, state, monkeypatch):
    repo = proving_repo(tmp_path, {P: {"lane_plan": {"children": [LEXER]}}, f"{P}#proofs": "proofs:screenshot"})
    outcome = run_lanes_over(repo, [], monkeypatch)

    assert outcome.exit_code == 0, [report["reason"] for report in outcome.reports]
    assert repo.statuses() == {P: "done"}
    (report,) = outcome.reports
    assert (report["queue_status"], report["missing_manual_proofs"], report["missing_proof_level"]) == ("done", [], False)
    assert report["delegation"]["proof_session"] is True
    # It ran after the child landed, in the parent's worktree, told which proofs to make and not to push.
    prompt = (repo.snapshots / f"{P}#proofs.prompt").read_text(encoding="utf-8")
    assert "## Manual proofs at the final head" in prompt and "`screenshot`" in prompt and "## No push" in prompt
    assert (repo.snapshots / f"{P}#proofs.json").read_text(encoding="utf-8")  # it saw the queue
    assert git(repo.root, "log", "-1", "--format=%s") == f"{P}.lexer"  # the child's commit landed; the session made none


def test_a_proof_session_that_makes_no_proof_fails_the_parent_s_final_check(tmp_path, state, monkeypatch):
    repo = proving_repo(tmp_path, {P: {"lane_plan": {"children": [LEXER]}}, f"{P}#proofs": "plan"})
    base = repo.head()
    outcome = run_lanes_over(repo, [], monkeypatch)

    assert repo.statuses() == {P: "failed"}
    (report,) = outcome.reports
    assert (report["decision"], report["missing_manual_proofs"]) == (
        "stop_failed",
        ["Missing verified_commit_sha (required when the slice requires manual proof)", "screenshot"],
    )
    assert repo.head() == base


def test_a_proof_session_that_commits_fails_the_parent_and_lands_nothing(tmp_path, state, monkeypatch):
    repo = proving_repo(tmp_path, {P: {"lane_plan": {"children": [LEXER]}}, f"{P}#proofs": "done"})
    base = repo.head()
    outcome = run_lanes_over(repo, [], monkeypatch)

    assert repo.statuses() == {P: "failed"}
    (report,) = outcome.reports
    assert report["reason"].startswith(f"The manual-proof session of slice {P} moved its lane branch from ")
    assert repo.head() == base


def test_a_revision_that_throws_away_a_landed_child_s_commit_fails_the_parent(tmp_path, state, monkeypatch):
    plan = {"children": [LEXER, dict(LEXER, child_id="later", allowed_paths=["src/later/"])], "revise_after": ["lexer"]}
    repo = proving_repo(tmp_path, {P: {"lane_plan": plan}, f"{P}#revision": "reset-one"}, manual_proof=())
    base = repo.head()
    outcome = run_lanes_over(repo, [], monkeypatch)

    assert repo.statuses() == {P: "failed"}
    (report,) = outcome.reports
    assert report["reason"].startswith(f"Supervisor error judging slice {P}: the commits of child lanes lexer are no longer")
    assert repo.head() == base


def test_a_proof_session_that_writes_a_lane_plan_fails_the_parent(tmp_path, state, monkeypatch):
    repo = proving_repo(tmp_path, {P: {"lane_plan": {"children": [LEXER]}}, f"{P}#proofs": {"lane_plan": {"children": [LEXER]}}})
    outcome = run_lanes_over(repo, [], monkeypatch)

    assert repo.statuses() == {P: "failed"}
    (report,) = outcome.reports
    assert report["reason"] == (
        f"The manual-proof session of slice {P} wrote a lane_plan in its handoff, and the slice can't delegate again."
    )


def test_the_proof_session_is_charged_to_the_run_s_budget_when_the_plan_is_accepted(tmp_path, state, monkeypatch):
    # A budget of two: the parent's own lane and its one child, so no room for the session its proofs need.
    repo = proving_repo(tmp_path, {P: {"lane_plan": {"children": [LEXER]}}}, limit=2)
    outcome = run_lanes_over(repo, [], monkeypatch)

    assert repo.statuses() == {P: "failed"}
    (report,) = outcome.reports
    assert report["delegation"]["plan_refusal"] == [
        "the plan starts 1 child lanes and the session that makes the slice's manual proofs, and the run's "
        "autonomous budget has 1 left"
    ]
    assert not ran(repo, f"{P}.lexer")


def test_a_slice_without_manual_proofs_has_no_proof_session(tmp_path, state, monkeypatch):
    repo = proving_repo(tmp_path, {P: {"lane_plan": {"children": [LEXER]}}}, manual_proof=())
    outcome = run_lanes_over(repo, [], monkeypatch)

    assert repo.statuses() == {P: "done"}, outcome.stderr
    (report,) = outcome.reports
    assert report["delegation"]["proof_session"] is False
    assert not ran(repo, f"{P}#proofs")
