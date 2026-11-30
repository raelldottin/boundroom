"""A delegating slice's manual proofs (owner decision 4 on #323): one session for the parent, at the final head.

Once every child has landed on the parent's lane branch, a runner session for the parent runs in its worktree,
with the parent's lane profile (no push), to make the slice's manual proofs. Its handoff's proofs go to the
parent's final check, which checks them as for any slice. The session is charged to the run's budget when the plan
is accepted. A slice without manual proofs gets no such session.

Real Git, a real queue and lane root; the scripted agent is the only stand-in.
"""

from __future__ import annotations

import hashlib
import json
import os
from pathlib import Path
from typing import Any

import pytest

from automation.supervisor import run_lanes
from automation.tests.run_lanes_fixtures import (
    QUEUE,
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


# --- proof files once the lane's worktree is removed (owner decision on #323, 2026-11-30) ------------

S = "proving"
PROOFS_IGNORED = "automation/handoffs/\n*.marker\nautomation/proofs/\n"


def proving_slice_repo(tmp_path: Path, *, ignore: str = PROOFS_IGNORED) -> Repo:
    """A slice that isn't delegating and requires a manual proof, which its runner makes and doesn't commit."""
    record = slice_record(S, 10, allowed_paths=["docs/"], manual_proof=["screenshot"])
    document = queue_document([record], handoff_timeout_seconds=600)
    repo = make_repo(tmp_path / "case", document, extra_files={".gitignore": ignore})
    repo.behave({S: "proofs:screenshot"})
    return repo


def kept_dirs(root: Path) -> list[Path]:
    return sorted(root.rglob("*.proofs"))


def test_by_default_a_landed_lane_s_proof_files_go_with_its_worktree(tmp_path, state, monkeypatch):
    # They are no longer needed: the final check read them, and the copied handoff records each one's path and sha256.
    repo = proving_slice_repo(tmp_path)
    outcome = run_lanes_over(repo, [], monkeypatch)

    assert repo.statuses() == {S: "done"}, outcome.stderr
    (report,) = outcome.reports
    assert report["missing_manual_proofs"] == []
    assert report["lane"]["worktree_kept"] is False and not Path(report["lane"]["worktree"]).exists()
    assert "kept_proof_files" not in report["lane"]
    assert kept_dirs(repo.root) == [] and not (repo.root / "automation/proofs").exists()
    (handoff,) = sorted((repo.root / "automation/handoffs").glob(f"*-{S}.json"))
    (proof,) = json.loads(handoff.read_text(encoding="utf-8"))["provided_proofs"]
    assert proof["path"] == f"automation/proofs/{S}/screenshot.txt" and len(proof["sha256"]) == 64


def test_keep_proof_files_keeps_them_beside_the_handoff_where_no_later_run_sees_a_change(tmp_path, state, monkeypatch):
    repo = proving_slice_repo(tmp_path)
    outcome = run_lanes_over(repo, ["--keep-proof-files"], monkeypatch)

    assert repo.statuses() == {S: "done"}, outcome.stderr
    (report,) = outcome.reports
    assert not Path(report["lane"]["worktree"]).exists()  # the worktree still goes; only the proof files stay
    (handoff,) = sorted((repo.root / "automation/handoffs").glob(f"*-{S}.json"))
    kept = handoff.with_name(f"{handoff.stem}.proofs") / "screenshot.txt"
    assert report["lane"]["kept_proof_files"] == [kept.relative_to(repo.root).as_posix()]
    proof = json.loads(handoff.read_text(encoding="utf-8"))["provided_proofs"][0]
    assert hashlib.sha256(kept.read_bytes()).hexdigest() == proof["sha256"]  # the very file the final check read
    # Nothing a later run sees as a change: only the supervisor's own queue write shows.
    assert git(repo.root, "status", "--porcelain", "--untracked-files=all") == f"M {QUEUE}"
    assert not (repo.root / "automation/proofs").exists()  # never in the repository's own proofs directory


def test_keep_proof_files_keeps_a_delegating_parent_s_proof_session_files(tmp_path, state, monkeypatch):
    repo = proving_repo(tmp_path, {P: {"lane_plan": {"children": [LEXER]}}, f"{P}#proofs": "proofs:screenshot"})
    outcome = run_lanes_over(repo, ["--keep-proof-files"], monkeypatch)

    assert repo.statuses() == {P: "done"}, outcome.stderr
    (report,) = outcome.reports
    (kept,) = report["lane"]["kept_proof_files"]
    assert kept.endswith(".proofs/screenshot.txt") and (repo.root / kept).is_file()


def test_keep_proof_files_never_follows_a_symbolic_link_nor_copies_a_committed_file(tmp_path, state):
    # The lane and the repository are real Git worktrees; the runner left a link to a file outside, a proof it
    # committed, and a plain proof. Only the plain one is kept, and the link's target is never read.
    repo = proving_slice_repo(tmp_path)
    lane = tmp_path / "lane"
    git(repo.root, "worktree", "add", "-q", "-b", "lane", str(lane))
    secret = tmp_path / "secret.txt"
    secret.write_text("not a proof\n", encoding="utf-8")
    proofs = lane / "automation/proofs" / S
    proofs.mkdir(parents=True)
    (proofs / "plain.txt").write_text("proof\n", encoding="utf-8")
    (proofs / "link.txt").symlink_to(secret)
    (proofs / "committed.txt").write_text("committed\n", encoding="utf-8")
    git(lane, "add", "-f", f"automation/proofs/{S}/committed.txt")
    git(lane, "commit", "-qm", "a committed proof")
    handoff = lane / "automation/handoffs/20261130T000000Z-proving.json"
    handoff.parent.mkdir(parents=True)
    handoff.write_text("{}", encoding="utf-8")

    kept, warning = run_lanes.keep_proof_files(repo.root, lane, handoff, S, [QUEUE, "automation/handoffs/"], dict(os.environ))

    destination = repo.root / "automation/handoffs/20261130T000000Z-proving.proofs"
    assert kept == ["automation/handoffs/20261130T000000Z-proving.proofs/plain.txt"]
    assert sorted(path.name for path in destination.iterdir()) == ["plain.txt"]
    assert warning is not None and f"automation/proofs/{S}/link.txt: it isn't a regular file" in warning
    assert "committed.txt" not in warning  # it landed with the commits, so it was never a candidate


def lane_with_a_proof(tmp_path: Path) -> tuple[Repo, Path, Path]:
    """A repository, a real lane worktree of it holding one uncommitted proof, and that lane's handoff."""
    repo = proving_slice_repo(tmp_path)
    lane = tmp_path / "lane"
    git(repo.root, "worktree", "add", "-q", "-b", "lane", str(lane))
    (lane / "automation/proofs" / S).mkdir(parents=True)
    (lane / "automation/proofs" / S / "plain.txt").write_text("proof\n", encoding="utf-8")
    handoff = lane / "automation/handoffs/20261130T000000Z-proving.json"
    handoff.parent.mkdir(parents=True)
    handoff.write_text("{}", encoding="utf-8")
    return repo, lane, handoff


def test_keep_proof_files_writes_nothing_through_a_link_where_the_kept_files_go(tmp_path, state):
    repo, lane, handoff = lane_with_a_proof(tmp_path)
    elsewhere = tmp_path / "elsewhere"
    elsewhere.mkdir()
    (repo.root / "automation/handoffs").mkdir(parents=True)
    (repo.root / "automation/handoffs/20261130T000000Z-proving.proofs").symlink_to(elsewhere)

    kept, warning = run_lanes.keep_proof_files(repo.root, lane, handoff, S, [QUEUE, "automation/handoffs/"], dict(os.environ))

    assert kept == [] and list(elsewhere.iterdir()) == []
    assert warning is not None and "is a symbolic link" in warning


def test_keep_proof_files_reports_a_copy_it_cannot_make_instead_of_raising(tmp_path, state):
    # A file sits where the kept directory would go: that proof isn't kept, and the caller still removes the worktree.
    repo, lane, handoff = lane_with_a_proof(tmp_path)
    (repo.root / "automation/handoffs").mkdir(parents=True)
    (repo.root / "automation/handoffs/20261130T000000Z-proving.proofs").write_text("in the way\n", encoding="utf-8")

    kept, warning = run_lanes.keep_proof_files(repo.root, lane, handoff, S, [QUEUE, "automation/handoffs/"], dict(os.environ))

    assert kept == []
    assert warning is not None and f"automation/proofs/{S}/plain.txt: it couldn't be copied" in warning


@pytest.mark.parametrize("spelled", ["relative", "absolute"])
def test_keep_proof_files_keeps_nothing_where_a_later_run_would_see_it_as_a_change(tmp_path, state, monkeypatch, spelled):
    # The handoff directory here is neither supervisor-owned nor ignored, only the handoffs in it, so files kept
    # beside a handoff would make the next run refuse the repository's worktree. They go, with a warning. A
    # --handoff-dir spelled as an absolute path into the repository is the repository's all the same.
    repo = proving_slice_repo(tmp_path, ignore="*.marker\nautomation/proofs/\nnotes/handoffs/*.json\n")
    handoff_dir = "notes/handoffs" if spelled == "relative" else str(repo.root / "notes/handoffs")
    outcome = run_lanes_over(repo, ["--keep-proof-files", "--handoff-dir", handoff_dir], monkeypatch)

    assert repo.statuses() == {S: "done"}, outcome.stderr
    (report,) = outcome.reports
    assert report["lane"]["kept_proof_files"] == []
    assert f"warning: the proof files of slice {S} weren't kept" in outcome.stderr
    assert kept_dirs(repo.root) == []
    assert git(repo.root, "status", "--porcelain", "--untracked-files=all") == f"M {QUEUE}"
