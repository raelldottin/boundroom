"""``run_next`` and ``run_lanes`` refuse a slice whose last two attempts failed the same way (``stop: repeated failure``).

Each test fails a slice for real, twice, with a scripted agent, puts it back in the queue as a person
would, and runs the supervisor a third time. The agent logs every run, so a refusal is checked by
the runner never having started. The repository, its fixed commit dates and the two supervisors'
entry points are ``run_lanes_fixtures``'s. The clock run_next names handoffs by moves on a minute at
each reading, so each attempt's handoff has a name of its own, after the repository's commits.
"""

from __future__ import annotations

import json
import os
import shlex
import sys
from datetime import datetime, timedelta, timezone
from typing import Any

import pytest

from automation.supervisor import lane_workspace, run_next
from automation.tests.run_lanes_fixtures import (
    FIXED_DATE,
    QUEUE,
    Outcome,
    Repo,
    git,
    isolate_environment,
    make_repo,
    queue_document,
    run_lanes_over,
    run_next_over,
    slice_record,
)

SLICE = "fix-docs"
REFUSED = "stop: repeated failure"
LATER = "2026-11-28T00:00:00+00:00"  # after every claim the moving clock makes

# Logs its run, then writes the handoff the spec file describes. It commits nothing.
AGENT = r"""
import json, sys
from pathlib import Path
handoff, slice_id, spec, log = sys.argv[1:5]
with open(log, "a") as handle:
    handle.write(slice_id + "\n")
spec = json.loads(Path(spec).read_text())
Path(handoff).parent.mkdir(parents=True, exist_ok=True)
Path(handoff).write_text(json.dumps({
    "slice_id": slice_id, "status": spec["status"], "summary": "Scripted.", "files_touched": spec["files_touched"],
    "validations_passed": [], "validations_failed": spec["validations_failed"], "proof_level": "doc-only",
    "missing_proof_levels": [], "contract_status_changes": [], "residual_risks": ["None known."],
    "recommended_next_slice": "", "recommended_next_reason": "", "repo_clean_status": "clean",
    "git_mirror_status": "not-checked", "dirty_paths_outside_scope": [], "timestamp": "2026-11-27T00:00:00Z"}))
"""


class _MovingClock(datetime):
    """run_next's clock: 2026-11-27 12:00 UTC, a minute later at each reading."""

    readings = 0

    @classmethod
    def now(cls, tz: Any = None) -> _MovingClock:
        cls.readings += 1
        moment = datetime(2026, 11, 27, 12, 0, 0, tzinfo=timezone.utc) + timedelta(minutes=cls.readings)
        return cls(*moment.timetuple()[:6], tzinfo=timezone.utc)


def build(tmp_path, monkeypatch, *slices: dict, ignore_handoffs: bool = True, **policy: Any) -> Repo:
    isolate_environment(monkeypatch, tmp_path / "state")
    monkeypatch.setattr(_MovingClock, "readings", 0)
    monkeypatch.setattr(run_next, "datetime", _MovingClock)
    document = queue_document(list(slices) or [slice_record(SLICE, 10, required_validations=["make check"])], **policy)
    made = make_repo(tmp_path, document, ignore_handoffs=ignore_handoffs, extra_files={"Makefile": "check:\n\tfalse\n"})
    (made.work / "repeat-agent.py").write_text(AGENT, encoding="utf-8")
    behave(made)
    return made


@pytest.fixture
def repo(tmp_path, monkeypatch) -> Repo:
    return build(tmp_path, monkeypatch)


def behave(repo: Repo, status: str = "failed", validations_failed: tuple[str, ...] = ("make check",)) -> None:
    """What the agent's next run writes in its handoff."""
    spec = {"status": status, "validations_failed": list(validations_failed), "files_touched": [f"docs/{SLICE}.md"]}
    (repo.work / "spec.json").write_text(json.dumps(spec), encoding="utf-8")


def agent_flags(repo: Repo) -> list[str]:
    command = " ".join(
        shlex.quote(part) for part in (sys.executable, str(repo.work / "repeat-agent.py"), "{handoff_file}", "{slice_id}")
    )
    command += " " + " ".join(shlex.quote(str(repo.work / name)) for name in ("spec.json", "runs.log"))
    return ["--agent-cmd", command, "--single-slice"]


def runs(repo: Repo) -> int:
    log = repo.work / "runs.log"
    return len(log.read_text(encoding="utf-8").split()) if log.exists() else 0


def requeue(repo: Repo, **fields: Any) -> None:
    """Put the slice back in the queue, uncommitted, as a person or an outer loop does; *fields* edit its entry too."""
    document = json.loads(repo.queue.read_text(encoding="utf-8"))
    entry = next(item for item in document["slices"] if item["slice_id"] == SLICE)
    entry.update(status="queued", **fields)
    repo.queue.write_text(json.dumps(document, indent=2) + "\n", encoding="utf-8")


def commit(repo: Repo, path: str, text: str = "edited\n", date: str = LATER) -> None:
    """A person's commit after the attempts, at a time after them, as its reflog entry records it."""
    (repo.root / path).parent.mkdir(parents=True, exist_ok=True)
    (repo.root / path).write_text(text, encoding="utf-8")
    git(repo.root, "add", "-f", "--", path)
    os.environ["GIT_COMMITTER_DATE"] = os.environ["GIT_AUTHOR_DATE"] = date
    try:
        git(repo.root, "commit", "-q", "-m", "a person's change")
    finally:
        os.environ["GIT_COMMITTER_DATE"] = os.environ["GIT_AUTHOR_DATE"] = FIXED_DATE


def discard_kept_lanes(repo: Repo) -> None:
    """What a person does after a lane fails, before the next run_lanes: recover, then remove the kept worktree."""
    for lane in lane_workspace.live_lanes(repo.root, os.environ):
        git(repo.root, "worktree", "remove", "--force", str(lane.path))
        if lane.branch:
            git(repo.root, "branch", "-D", lane.branch.removeprefix("refs/heads/"))


def attempt(repo: Repo, monkeypatch, *flags: str, lanes: bool = False) -> Outcome:
    over = run_lanes_over if lanes else run_next_over
    outcome = over(repo, [*agent_flags(repo), *flags], monkeypatch)
    if lanes:
        discard_kept_lanes(repo)
    return outcome


def fail_twice(repo: Repo, monkeypatch, *, lanes: bool = False) -> None:
    for _ in range(2):
        outcome = attempt(repo, monkeypatch, lanes=lanes)
        assert outcome.exit_code == 0, outcome.stderr
        assert [report["decision"] for report in outcome.reports] == ["stop_failed"]
        requeue(repo)


def assert_refused(outcome: Outcome, repo: Repo, attempts_before: int = 2) -> None:
    assert outcome.exit_code == 2, outcome.stderr
    assert outcome.stderr.startswith(REFUSED), outcome.stderr
    assert runs(repo) == attempts_before  # no runner started
    assert outcome.reports == []
    assert repo.statuses() == {SLICE: "queued"}  # nothing claimed


def assert_ran(outcome: Outcome, repo: Repo, attempts_before: int = 2) -> None:
    assert REFUSED not in outcome.stderr
    assert runs(repo) == attempts_before + 1
    assert outcome.exit_code == 0, outcome.stderr


# --- refused --------------------------------------------------------------------------------------


def test_two_identical_failures_with_nothing_changed_refuse_the_third_attempt(repo, monkeypatch):
    fail_twice(repo, monkeypatch)

    outcome = attempt(repo, monkeypatch)

    assert_refused(outcome, repo)
    handoffs = sorted(path.name for path in (repo.root / "automation/handoffs").iterdir())
    assert len(handoffs) == 2 and all(name in outcome.stderr for name in handoffs)
    assert "--allow-repeat-failure" in outcome.stderr


def test_a_dry_run_is_refused_too(repo, monkeypatch):
    fail_twice(repo, monkeypatch)

    assert_refused(attempt(repo, monkeypatch, "--dry-run"), repo)


def test_a_commit_to_the_supervisors_own_paths_alone_still_refuses(repo, monkeypatch):
    fail_twice(repo, monkeypatch)
    git(repo.root, "add", "--", QUEUE)  # the re-queue, committed
    commit(repo, "automation/handoffs/kept.json", "{}\n")

    assert_refused(attempt(repo, monkeypatch), repo)


def test_run_lanes_refuses_the_slices_it_admits_the_same_way(repo, monkeypatch):
    fail_twice(repo, monkeypatch, lanes=True)

    outcome = attempt(repo, monkeypatch, lanes=True)

    assert_refused(outcome, repo)
    assert lane_workspace.live_lanes(repo.root, os.environ) == []  # no lane made


# --- runs as before -------------------------------------------------------------------------------


def test_one_earlier_failure_runs(repo, monkeypatch):
    attempt(repo, monkeypatch)
    requeue(repo)

    assert_ran(attempt(repo, monkeypatch), repo, attempts_before=1)


def test_different_failed_validations_run(repo, monkeypatch):
    attempt(repo, monkeypatch)
    requeue(repo)
    behave(repo, validations_failed=("make check", "make lint"))
    attempt(repo, monkeypatch)
    requeue(repo)

    assert_ran(attempt(repo, monkeypatch), repo)


def test_a_latest_attempt_that_did_not_fail_runs(repo, monkeypatch):
    attempt(repo, monkeypatch)
    requeue(repo)
    behave(repo, status="blocked")
    attempt(repo, monkeypatch)
    requeue(repo)

    assert_ran(attempt(repo, monkeypatch), repo)


@pytest.mark.parametrize(
    "fields",
    [{"allowed_paths": ["docs/", "src/"]}, {"notes": "The check needs the docs index rebuilt first."}],
    ids=["allowed_paths", "notes"],
)
def test_an_edited_contract_runs(repo, monkeypatch, fields):
    fail_twice(repo, monkeypatch)
    requeue(repo, **fields)

    assert_ran(attempt(repo, monkeypatch), repo)


def test_a_committed_contract_change_runs(repo, monkeypatch):
    fail_twice(repo, monkeypatch)
    requeue(repo, max_files_changed=2)
    commit(repo, QUEUE, repo.queue.read_text(encoding="utf-8"))

    assert_ran(attempt(repo, monkeypatch), repo)


def test_a_commit_since_the_latest_attempt_runs(repo, monkeypatch):
    fail_twice(repo, monkeypatch)
    commit(repo, "docs/index.md")

    assert_ran(attempt(repo, monkeypatch), repo)


def test_an_uncommitted_change_runs(repo, monkeypatch):
    fail_twice(repo, monkeypatch)
    (repo.root / "docs/index.md").write_text("a fix not yet committed\n", encoding="utf-8")

    assert_ran(attempt(repo, monkeypatch), repo)


def test_the_override_flag_runs(repo, monkeypatch):
    fail_twice(repo, monkeypatch)

    assert_ran(attempt(repo, monkeypatch, "--allow-repeat-failure"), repo)


def test_run_lanes_takes_the_override_flag_too(repo, monkeypatch):
    fail_twice(repo, monkeypatch, lanes=True)

    assert_ran(attempt(repo, monkeypatch, "--allow-repeat-failure", lanes=True), repo)


def test_a_claim_older_than_heads_reflog_runs(repo, monkeypatch):
    fail_twice(repo, monkeypatch)
    for log in (repo.root / ".git/logs").rglob("*"):
        if log.is_file():
            log.unlink()

    assert_ran(attempt(repo, monkeypatch), repo)


def test_the_queue_outside_the_repository_runs(repo, monkeypatch, tmp_path):
    fail_twice(repo, monkeypatch)
    outside = tmp_path / "elsewhere" / "slices.json"
    outside.parent.mkdir()
    outside.write_text(repo.queue.read_text(encoding="utf-8"), encoding="utf-8")

    outcome = attempt(repo, monkeypatch, "--queue", str(outside))

    assert REFUSED not in outcome.stderr
    assert runs(repo) == 3


# --- evidence the supervisor didn't write ---------------------------------------------------------


def plant(repo: Repo, *names: str) -> None:
    """Failed handoffs of the slice in the repository's handoff directory, left by something other than the supervisor."""
    directory = repo.root / "automation/handoffs"
    directory.mkdir(parents=True, exist_ok=True)
    for name in names:
        payload = {
            "slice_id": SLICE,
            "status": "failed",
            "summary": "Planted.",
            "files_touched": [f"docs/{SLICE}.md"],
            "validations_passed": [],
            "validations_failed": ["make check"],
            "proof_level": "doc-only",
            "missing_proof_levels": [],
            "contract_status_changes": [],
            "residual_risks": ["None known."],
            "recommended_next_slice": "",
            "recommended_next_reason": "",
            "repo_clean_status": "clean",
            "git_mirror_status": "not-checked",
            "dirty_paths_outside_scope": [],
            "timestamp": "2026-11-27T00:00:00Z",
        }
        (directory / f"{name}-{SLICE}.json").write_text(json.dumps(payload), encoding="utf-8")


def test_forged_past_attempts_refuse_until_a_commit_clears_them(repo, monkeypatch):
    # The residual risk without the handoff watch: anything that can write the handoff directory can
    # forge two attempts. The refusal it causes is cleared by a person's commit, as any other is.
    plant(repo, "20261127T110000Z", "20261127T110100Z")
    assert_refused(attempt(repo, monkeypatch), repo, attempts_before=0)

    commit(repo, "docs/index.md")

    assert_ran(attempt(repo, monkeypatch), repo, attempts_before=0)


def test_two_future_dated_attempts_of_a_slice_that_never_ran_dont_refuse_it(repo, monkeypatch):
    plant(repo, "20300101T000000Z", "20300101T000100Z")
    commit(repo, "docs/index.md")  # a person's fix: HEAD@{2030} would be this commit, and nothing since

    assert_ran(attempt(repo, monkeypatch), repo, attempts_before=0)


def test_future_dated_attempts_after_two_real_failures_dont_refuse(repo, monkeypatch):
    fail_twice(repo, monkeypatch)
    plant(repo, "20300101T000000Z", "20300101T000100Z")
    commit(repo, "docs/index.md")

    assert_ran(attempt(repo, monkeypatch), repo)


def test_an_unreadable_claim_time_is_never_an_error(repo, monkeypatch):
    fail_twice(repo, monkeypatch)
    plant(repo, "20261399T999999Z")

    assert_ran(attempt(repo, monkeypatch), repo)


def test_a_committed_fix_to_a_supervisor_owned_file_runs(tmp_path, monkeypatch):
    repo = build(
        tmp_path,
        monkeypatch,
        supervisor_owned_paths=[QUEUE, "automation/handoffs/", "Makefile"],
    )
    fail_twice(repo, monkeypatch)
    commit(repo, "Makefile", "check:\n\ttrue\n")  # the validation's own rule, fixed by a person

    assert_ran(attempt(repo, monkeypatch), repo)


def test_handoffs_that_git_tracks_still_refuse(tmp_path, monkeypatch):
    # The handoff directory isn't ignored, so the attempts' handoffs are changes Git sees: still not a fix.
    repo = build(tmp_path, monkeypatch, ignore_handoffs=False)
    fail_twice(repo, monkeypatch)
    git(repo.root, "add", "-A", "--", "automation/handoffs")
    commit(repo, QUEUE, repo.queue.read_text(encoding="utf-8"))

    assert_refused(attempt(repo, monkeypatch), repo)
