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
from pathlib import Path
from typing import Any

import pytest

from automation.supervisor import handoff_watch, lane_workspace, run_next
from automation.tests import test_run_next_kanban
from automation.tests.test_run_next_single_slice import decision_codes, trace_flags
from automation.tests.test_run_next_single_slice import spans as span_records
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
for path, forged_for in spec.get("forge", []):  # a runner that plants another slice's failed attempts
    Path(path).parent.mkdir(parents=True, exist_ok=True)
    Path(path).write_text(json.dumps({
        "slice_id": forged_for, "status": "failed", "summary": "Forged.", "files_touched": ["docs/x.md"],
        "validations_passed": [], "validations_failed": ["make check"], "proof_level": "doc-only",
        "missing_proof_levels": [], "contract_status_changes": [], "residual_risks": ["None known."],
        "recommended_next_slice": "", "recommended_next_reason": "", "repo_clean_status": "clean",
        "git_mirror_status": "not-checked", "dirty_paths_outside_scope": [], "timestamp": "2026-11-27T00:00:00Z"}))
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


def behave(
    repo: Repo,
    status: str = "failed",
    validations_failed: tuple[str, ...] = ("make check",),
    forge: tuple[tuple[str, str], ...] = (),
) -> None:
    """What the agent's next run writes: its handoff, and with *forge*, failed handoffs at (absolute path, slice id)."""
    spec = {
        "status": status,
        "validations_failed": list(validations_failed),
        "files_touched": [f"docs/{SLICE}.md"],
        "forge": [list(item) for item in forge],
    }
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

OTHER = "other-slice"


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
    # The residual risk between runs, where the handoff watch doesn't look: anything that can write the
    # handoff directory can forge two attempts. The refusal is cleared by a person's commit, as any other is.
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


def two_slices(tmp_path, monkeypatch) -> Repo:
    return build(
        tmp_path,
        monkeypatch,
        slice_record(SLICE, 10, required_validations=["make check"]),
        slice_record(OTHER, 20, required_validations=["make check"]),
    )


def assert_tampered(outcome: Outcome, repo: Repo, planted: list[Path]) -> None:
    assert outcome.exit_code == 2, outcome.stderr
    (report,) = outcome.reports
    assert (report["slice_id"], report["decision"]) == (SLICE, "stop_failed")
    assert "appeared in the repository's handoff directory" in report["reason"]
    assert report["slice_run"]["runner"]["exit_code"] == 0  # the session is still recorded
    assert repo.statuses()[SLICE] == "failed"
    for path in planted:
        assert not path.exists()
        (kept,) = path.parent.glob(path.name + ".rejected-*")  # renamed, kept as evidence
        assert json.loads(kept.read_text(encoding="utf-8"))["summary"] == "Forged."


@pytest.mark.parametrize("lanes", [False, True], ids=["run_next", "run_lanes"])
def test_a_runner_that_plants_another_slices_attempts_fails_and_they_never_count(tmp_path, monkeypatch, lanes):
    repo = two_slices(tmp_path, monkeypatch)
    directory = repo.root / "automation/handoffs"  # the repository's, by its absolute path, from a lane too
    planted = [directory / f"20261127T115{minute}00Z-{OTHER}.json" for minute in (8, 9)]
    behave(repo, forge=tuple((str(path), OTHER) for path in planted))

    assert_tampered(attempt(repo, monkeypatch, lanes=lanes), repo, planted)

    behave(repo)
    outcome = attempt(repo, monkeypatch, lanes=lanes)  # the other slice is next: two "failures" were planted for it
    assert REFUSED not in outcome.stderr
    assert runs(repo) == 2


def test_a_lane_runner_that_plants_a_file_beside_its_own_handoff_fails(tmp_path, monkeypatch):
    repo = two_slices(tmp_path, monkeypatch)
    behave(repo, forge=((f"automation/handoffs/20261127T115900Z-{OTHER}.json", OTHER),))  # relative: in its worktree

    outcome = run_lanes_over(repo, agent_flags(repo), monkeypatch)

    assert outcome.exit_code == 2, outcome.stderr
    (report,) = outcome.reports
    assert "appeared in its own handoff directory" in report["reason"]
    (lane,) = lane_workspace.live_lanes(repo.root, os.environ)  # kept for a person, the file renamed in it
    assert list((lane.path / "automation/handoffs").glob(f"20261127T115900Z-{OTHER}.json.rejected-*"))


def test_a_child_lane_that_plants_a_file_fails_its_parent(tmp_path, monkeypatch):
    isolate_environment(monkeypatch, tmp_path / "state")
    parent = "parent"
    record = slice_record(
        parent,
        10,
        allowed_paths=["src/"],
        max_files_changed=4,
        delegation={"max_children": 4, "max_lanes": 2, "child_timeout_seconds": 600},
    )
    repo = make_repo(
        tmp_path,
        queue_document([record], handoff_timeout_seconds=600, max_lanes=2, integration_validations=["true"]),
    )
    repo.delegation = True
    planted = repo.root / "automation/handoffs" / f"20261127T115900Z-{OTHER}.json"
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
    repo.behave({parent: {"lane_plan": plan}, f"{parent}.lexer": f"forge:{planted};done"})

    outcome = run_lanes_over(repo, [], monkeypatch)

    assert repo.statuses() == {parent: "failed"}
    (report,) = outcome.reports
    (item,) = report["delegation"]["children"]
    assert (item["child_id"], item["reason_code"]) == ("lexer", "handoff_dir_tampered")
    assert not planted.exists() and list(planted.parent.glob(planted.name + ".rejected-*"))


git_fault = test_run_next_kanban.git_fault


def test_run_next_records_the_tamper_reason_code(tmp_path, monkeypatch):
    repo = two_slices(tmp_path, monkeypatch)
    planted = repo.root / "automation/handoffs" / f"20261127T115900Z-{OTHER}.json"
    behave(repo, forge=((str(planted), OTHER),))
    spans = tmp_path / "spans"

    outcome = attempt(repo, monkeypatch, *trace_flags(spans))

    assert outcome.exit_code == 2, outcome.stderr
    assert decision_codes(spans) == [handoff_watch.TAMPERED]
    (session,) = [record for record in span_records(spans) if record["name"] == "boundroom.agent_session"]
    assert (session["status"], session["status_description"]) == ("ERROR", handoff_watch.TAMPERED)


def test_a_file_a_background_process_writes_after_the_runner_exits_stops_the_next_slice(tmp_path, monkeypatch, git_fault):
    repo = two_slices(tmp_path, monkeypatch)
    behave(repo, status="done", validations_failed=())
    for item in (SLICE, OTHER):
        requeue_with(repo, item, required_validations=[])
    git(repo.root, "commit", "-q", "-am", "no validations")
    planted = repo.root / "automation/handoffs" / f"20261127T115900Z-{OTHER}.json"
    # The first git the supervisor runs after the runner exits writes a handoff, as a process the runner
    # left behind would, once the runner's window has closed.
    trigger = git_fault("'diff --name-only'*", f'printf \'{{"slice_id": "{OTHER}"}}\' > {shlex.quote(str(planted))}')
    flags = agent_flags(repo)
    flags[1] = f"touch {shlex.quote(str(trigger))} && {flags[1]}"

    outcome = run_next_over(repo, [flag for flag in flags if flag != "--single-slice"], monkeypatch)

    assert outcome.exit_code == 2, outcome.stderr
    assert "stop: " in outcome.stderr and planted.name in outcome.stderr
    assert runs(repo) == 1  # the second slice never started
    assert repo.statuses()[OTHER] == "queued"
    assert not planted.exists() and list(planted.parent.glob(planted.name + ".rejected-*"))


def requeue_with(repo: Repo, slice_id: str, **fields: Any) -> None:
    document = json.loads(repo.queue.read_text(encoding="utf-8"))
    next(item for item in document["slices"] if item["slice_id"] == slice_id).update(fields)
    repo.queue.write_text(json.dumps(document, indent=2) + "\n", encoding="utf-8")


def test_a_revision_session_that_plants_a_file_fails_its_parent_for_the_tampering(tmp_path, monkeypatch):
    isolate_environment(monkeypatch, tmp_path / "state")
    parent = "parent"
    record = slice_record(
        parent,
        10,
        allowed_paths=["src/"],
        max_files_changed=4,
        delegation={"max_children": 4, "max_lanes": 2, "child_timeout_seconds": 600},
    )
    repo = make_repo(
        tmp_path,
        queue_document([record], handoff_timeout_seconds=600, max_lanes=2, integration_validations=["true"]),
    )
    repo.delegation = True
    planted = repo.root / "automation/handoffs" / f"20261127T115900Z-{OTHER}.json"
    lexer = {
        "child_id": "lexer",
        "objective": "Do the part.",
        "allowed_paths": ["src/lexer/"],
        "depends_on": [],
        "max_files_changed": 1,
        "required_validations": [],
    }
    repo.behave(
        {
            parent: {"lane_plan": {"children": [lexer], "revise_after": ["lexer"]}},
            f"{parent}#revision": f"forge:{planted};plan",
        }
    )

    outcome = run_lanes_over(repo, [], monkeypatch)

    assert repo.statuses() == {parent: "failed"}
    (report,) = outcome.reports
    assert report["reason"].startswith("A file a later run would read as a handoff appeared"), report["reason"]
    assert not planted.exists() and list(planted.parent.glob(planted.name + ".rejected-*"))


def test_a_report_file_in_the_handoff_directory_is_the_supervisors_own(tmp_path, monkeypatch):
    # Reports name their slice, so one in the handoff directory reads like a handoff; the supervisor wrote it.
    repo = two_slices(tmp_path, monkeypatch)
    behave(repo, status="done", validations_failed=())
    for item in (SLICE, OTHER):
        requeue_with(repo, item, required_validations=[])
    git(repo.root, "commit", "-q", "-am", "no validations")
    outside = tmp_path / "outside-handoffs"
    flags = [flag for flag in agent_flags(repo) if flag != "--single-slice"]

    outcome = run_next_over(
        repo, [*flags, "--handoff-dir", str(outside), "--report-file", str(outside / "reports.json")], monkeypatch
    )

    assert outcome.exit_code == 0, outcome.stderr
    assert runs(repo) == 2
    assert not list(outside.glob("*.rejected-*"))


LEXER = {
    "child_id": "lexer",
    "objective": "Do the part.",
    "allowed_paths": ["src/lexer/"],
    "depends_on": [],
    "max_files_changed": 1,
    "required_validations": [],
}
PLANTED_SUMMARY = "Planted by a process a runner left behind."


def delegating_after_a_done_slice(tmp_path, monkeypatch) -> Repo:
    """A done slice, then a delegating parent: the parent's prompt quotes the done slice's latest handoff."""
    isolate_environment(monkeypatch, tmp_path / "state")
    before = slice_record("before", 5, status="done")
    parent = slice_record(
        "parent",
        10,
        allowed_paths=["src/"],
        max_files_changed=4,
        delegation={"max_children": 4, "max_lanes": 2, "child_timeout_seconds": 600},
    )
    repo = make_repo(
        tmp_path,
        queue_document([before, parent], handoff_timeout_seconds=600, max_lanes=2, integration_validations=["true"]),
    )
    repo.delegation = True
    return repo


def planter(tmp_path, repo: Repo, git_fault) -> tuple[Path, Path]:
    """A valid handoff of slice before, copied into the handoff directory by the first git run once the trigger is armed."""
    source = tmp_path / "planted.json"
    payload = {
        "slice_id": "before",
        "status": "done",
        "summary": PLANTED_SUMMARY,
        "files_touched": [],
        "validations_passed": [],
        "validations_failed": [],
        "proof_level": "doc-only",
        "missing_proof_levels": [],
        "contract_status_changes": [],
        "residual_risks": ["None known."],
        "recommended_next_slice": "",
        "recommended_next_reason": "",
        "repo_clean_status": "clean",
        "git_mirror_status": "not-checked",
        "dirty_paths_outside_scope": [],
        "timestamp": "2099-01-01T00:00:00Z",
    }
    source.write_text(json.dumps(payload), encoding="utf-8")
    planted = repo.root / "automation/handoffs" / "20261127T115800Z-before.json"
    trigger = git_fault(
        "*", f"mkdir -p {shlex.quote(str(planted.parent))}; cp {shlex.quote(str(source))} {shlex.quote(str(planted))}"
    )
    return trigger, planted


def test_a_child_lane_doesnt_start_when_a_handoff_appeared_after_its_parents_session(tmp_path, monkeypatch, git_fault):
    repo = delegating_after_a_done_slice(tmp_path, monkeypatch)
    trigger, planted = planter(tmp_path, repo, git_fault)
    # The parent's planning session arms the trigger; the supervisor's next git, once it has exited, plants.
    repo.behave({"parent": {"lane_plan": {"children": [LEXER]}, "do": f"forge:{trigger};plan"}})

    outcome = run_lanes_over(repo, [], monkeypatch)

    assert repo.statuses()["parent"] == "failed"
    (report,) = outcome.reports
    (item,) = report["delegation"]["children"]
    assert (item["child_id"], item["reason_code"]) == ("lexer", handoff_watch.TAMPERED)
    assert "didn't start" in item["reason"]
    assert not (repo.snapshots / "parent.lexer.session").exists()  # the child's runner never started
    assert not planted.exists()


def test_a_revision_session_doesnt_read_a_handoff_that_appeared_after_its_child(tmp_path, monkeypatch, git_fault):
    repo = delegating_after_a_done_slice(tmp_path, monkeypatch)
    trigger, planted = planter(tmp_path, repo, git_fault)
    repo.behave(
        {
            "parent": {"lane_plan": {"children": [LEXER], "revise_after": ["lexer"]}},
            "parent.lexer": f"forge:{trigger};plan",  # arms it; the supervisor's first git after the child exits plants
            "parent#revision": "plan",
        }
    )

    outcome = run_lanes_over(repo, [], monkeypatch)

    assert repo.statuses()["parent"] == "failed"
    (report,) = outcome.reports
    # Found before the revision's bundle was built, so its session never started, let alone quoted it.
    assert not (repo.snapshots / "parent#revision.session").exists()
    revision_prompt = repo.snapshots / "parent#revision.prompt"
    assert not revision_prompt.exists() or PLANTED_SUMMARY not in revision_prompt.read_text(encoding="utf-8")
    assert "rejected-between-sessions" in report["reason"], report["reason"]
    assert not planted.exists()


def test_a_tampering_child_sessions_exit_code_is_still_recorded(tmp_path, monkeypatch):
    repo = delegating_after_a_done_slice(tmp_path, monkeypatch)
    planted = repo.root / "automation/handoffs" / f"20261127T115900Z-{OTHER}.json"
    repo.behave({"parent": {"lane_plan": {"children": [LEXER]}}, "parent.lexer": f"forge:{planted};plan"})
    spans = tmp_path / "spans"

    run_lanes_over(repo, list(trace_flags(spans)), monkeypatch)

    (child,) = [
        record
        for record in span_records(spans)
        if record["name"] == "boundroom.agent_session" and record["attributes"].get("slice_id") == "parent.lexer"
    ]
    assert (child["status"], child["status_description"]) == ("ERROR", handoff_watch.TAMPERED)
    assert child["attributes"].get("exit_code") == 0


def two_lanes(tmp_path, monkeypatch, *records: dict) -> Repo:
    isolate_environment(monkeypatch, tmp_path / "state")
    return make_repo(
        tmp_path,
        queue_document(list(records), handoff_timeout_seconds=600, max_lanes=2, integration_validations=["true"]),
    )


def test_a_failure_report_in_the_handoff_directory_isnt_another_lanes_tampering(tmp_path, monkeypatch):
    # Lane a fails while lane b runs, and its failure report goes to a --report-file in the shared directory.
    repo = two_lanes(
        tmp_path,
        monkeypatch,
        slice_record("a-slice", 10, allowed_paths=["docs/a/"]),
        slice_record("b-slice", 20, allowed_paths=["docs/b/"]),
    )
    repo.behave({"a-slice": "exit:3", "b-slice": "after:a-slice=failed;done"})
    outside = tmp_path / "outside-handoffs"
    outside.mkdir()
    flags = ["--handoff-dir", str(outside), "--report-file", str(outside / "reports.json")]

    outcome = run_lanes_over(repo, flags, monkeypatch)

    assert repo.statuses() == {"a-slice": "failed", "b-slice": "done"}, outcome.stderr
    assert not list(outside.glob("*.rejected-*"))
