"""The repeated-failure refusal's rules, and the two readers it adds (``repeat_failure``).

The rules are pure: each test calls one and checks what it returns. The readers, the handoff
directory listing and HEAD's reflog, are tested over a temporary directory and a real Git
repository. ``test_run_next_repeat_failure.py`` runs the whole check under ``run_next`` and
``run_lanes``.
"""

from __future__ import annotations

import json
import os
import subprocess
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Optional

import pytest

from automation.supervisor import repeat_failure
from automation.supervisor.repeat_failure import Attempt, Fingerprint, changes, contract, fingerprint, repeated

SLICE = "fix-parser"
OWNED = ["automation/queue/slices.json", "automation/handoffs/"]
IGNORED = ["automation/queue/slices.json", "automation/handoffs"]
MOMENT = datetime(2026, 11, 27, 12, 0, 0, tzinfo=timezone.utc)
NOW = datetime(2026, 11, 28, 0, 0, 0, tzinfo=timezone.utc)  # after every attempt below


def handoff(
    status: str = "failed",
    validations_failed: tuple[str, ...] = ("pytest -q",),
    files_touched: tuple[str, ...] = ("src/parser.py",),
    slice_id: str = SLICE,
    **fields: Any,
) -> dict:
    """A handoff valid against the schema."""
    return {
        "slice_id": slice_id,
        "status": status,
        "summary": "Scripted.",
        "files_touched": list(files_touched),
        "validations_passed": [],
        "validations_failed": list(validations_failed),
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
    } | fields


def attempt(minute: int, payload: Optional[dict]) -> Attempt:
    claimed = MOMENT.replace(minute=minute)
    return Attempt(f"{claimed.strftime('%Y%m%dT%H%M%SZ')}-{SLICE}.json", claimed, fingerprint(payload))


def record(**fields: Any) -> dict:
    return {
        "slice_id": SLICE,
        "title": "Fix the parser",
        "status": "queued",
        "priority": 10,
        "domain": "cli",
        "allowed_paths": ["src/"],
        "required_validations": ["pytest -q"],
        "depends_on": [],
        "max_files_changed": 3,
        "notes": "",
    } | fields


POLICY = {"consecutive_autonomous_limit": 5, "handoff_timeout_seconds": 60, "supervisor_owned_paths": OWNED}


def nothing_changed(**overrides: Any) -> list[str]:
    """``changes`` for a slice whose contract, commits and worktree are as the latest attempt left them, but *overrides*."""
    facts: dict[str, Any] = {
        "contract_now": contract(record(), POLICY),
        "contract_then": contract(record(status="failed"), POLICY),
        "changed_paths": [],
        "dirty_paths": [],
        "ignored": IGNORED,
    }
    return changes(**(facts | overrides))


# --- fingerprint ------------------------------------------------------------------------------------


def test_a_failed_handoff_is_its_status_its_failed_validations_and_its_touched_files():
    assert fingerprint(handoff(validations_failed=("b", "a", "b"), files_touched=("./src/y.py", "src/x.py"))) == Fingerprint(
        "failed", ("a", "b"), ("src/x.py", "src/y.py")
    )


@pytest.mark.parametrize("status", ["done", "blocked"])
def test_a_handoff_that_did_not_report_failed_is_no_known_failure(status):
    assert fingerprint(handoff(status=status)) is None


@pytest.mark.parametrize(
    "payload",
    [None, [], "failed", handoff() | {"status": "failing"}, {k: v for k, v in handoff().items() if k != "files_touched"}],
    ids=["missing", "a list", "a string", "an unknown status", "a missing field"],
)
def test_a_handoff_that_breaks_the_schema_is_no_known_failure(payload):
    assert fingerprint(payload) is None


def test_the_summary_and_other_prose_are_not_part_of_the_fingerprint():
    assert fingerprint(handoff(summary="First try.", residual_risks=["a"])) == fingerprint(
        handoff(summary="Second try.", residual_risks=["b"])
    )


# --- repeated: the last two attempts, newest first --------------------------------------------------


def test_two_identical_failures_are_repeated():
    assert repeated([attempt(2, handoff()), attempt(1, handoff())], NOW) == fingerprint(handoff())


@pytest.mark.parametrize("count", [0, 1])
def test_fewer_than_two_attempts_are_not_repeated(count):
    assert repeated([attempt(1, handoff())][:count], NOW) is None


def test_different_failed_validations_are_not_repeated():
    assert repeated([attempt(2, handoff(validations_failed=("ruff check",))), attempt(1, handoff())], NOW) is None


def test_different_touched_files_are_not_repeated():
    assert repeated([attempt(2, handoff(files_touched=("src/other.py",))), attempt(1, handoff())], NOW) is None


@pytest.mark.parametrize("status", ["done", "blocked"])
def test_a_latest_attempt_that_did_not_fail_is_not_repeated(status):
    assert repeated([attempt(2, handoff(status=status)), attempt(1, handoff(status=status))], NOW) is None


def test_an_unreadable_attempt_is_not_repeated():
    assert repeated([attempt(2, handoff()), attempt(1, None)], NOW) is None
    assert repeated([attempt(2, None), attempt(1, None)], NOW) is None


def test_only_the_last_two_attempts_count():
    # The latest and the one before it differ, so an older match with the latest doesn't count.
    attempts = [attempt(3, handoff()), attempt(2, handoff(validations_failed=())), attempt(1, handoff())]
    assert repeated(attempts, NOW) is None
    # And an older difference doesn't stop the last two from matching.
    attempts = [attempt(3, handoff()), attempt(2, handoff()), attempt(1, handoff(validations_failed=()))]
    assert repeated(attempts, NOW) == fingerprint(handoff())


def test_an_attempt_claimed_after_now_is_of_unknown_time():
    # A claim time is the supervisor's clock at the claim, so one in the future was written by
    # something else, or the clock went back: Git would answer HEAD@{<future>} with HEAD itself.
    future = Attempt(f"20300101T000000Z-{SLICE}.json", datetime(2030, 1, 1, tzinfo=timezone.utc), fingerprint(handoff()))
    assert repeated([future, attempt(1, handoff())], NOW) is None
    assert repeated([attempt(2, handoff()), future], NOW) is None
    # A claim at the very moment is not after it.
    assert repeated([attempt(2, handoff()), attempt(1, handoff())], MOMENT.replace(minute=2)) == fingerprint(handoff())


def test_an_attempt_of_unknown_claim_time_is_not_repeated():
    unknown = Attempt(f"20261399T999999Z-{SLICE}.json", None, fingerprint(handoff()))
    assert repeated([unknown, attempt(1, handoff())], NOW) is None
    assert repeated([attempt(2, handoff()), unknown], NOW) is None


# --- contract and changes -------------------------------------------------------------------------


def test_nothing_changed():
    assert nothing_changed() == []


def test_the_status_is_not_part_of_the_contract():
    assert contract(record(status="queued"), POLICY) == contract(record(status="failed"), POLICY)


@pytest.mark.parametrize(
    "fields",
    [
        {"allowed_paths": ["src/", "tests/"]},
        {"required_validations": []},
        {"notes": "Read the parser's README first."},
        {"max_files_changed": 4},
        {"acceptance_criteria": ["It parses."]},
    ],
    ids=["allowed_paths", "required_validations", "notes", "max_files_changed", "a field added"],
)
def test_a_changed_queue_entry_is_a_change(fields):
    assert nothing_changed(contract_now=contract(record(**fields), POLICY)) != []


def test_a_changed_queue_policy_is_a_change():
    assert nothing_changed(contract_now=contract(record(), POLICY | {"handoff_timeout_seconds": 600})) != []


def test_no_contract_at_the_attempts_commit_is_a_change():
    assert nothing_changed(contract_then=None) != []


def test_a_commit_outside_the_supervisors_paths_is_a_change():
    found = nothing_changed(changed_paths=["src/parser.py", "automation/queue/slices.json"])
    assert found and "src/parser.py" in " ".join(found)


def test_commits_to_the_supervisors_own_paths_alone_are_no_change():
    assert nothing_changed(changed_paths=["automation/queue/slices.json", "automation/handoffs/x.json"]) == []


def test_commits_git_could_not_list_are_a_change():
    assert nothing_changed(changed_paths=None) != []


def test_an_uncommitted_change_outside_the_supervisors_paths_is_a_change():
    assert nothing_changed(dirty_paths=["src/parser.py"]) != []
    assert nothing_changed(dirty_paths=["automation/queue/slices.json", "automation/handoffs/x.json"]) == []


def test_the_refusal_says_what_repeated_and_how_to_override():
    attempts = [attempt(2, handoff()), attempt(1, handoff())]
    message = repeat_failure.refusal_message(SLICE, attempts, Fingerprint("failed", ("pytest -q",), ("src/parser.py",)), "a" * 40)
    assert message.startswith("stop: repeated failure: ")
    for part in (SLICE, attempts[0].handoff, attempts[1].handoff, "pytest -q", "src/parser.py", "aaaaaaaaaaaa"):
        assert part in message
    assert "--allow-repeat-failure" in message
    # What the check can't see, so a person knows when the override is the right answer.
    for unseen in ("agent command", "runner profile", "environment", "Git ignores", "installed tools"):
        assert unseen in message


# --- the readers ----------------------------------------------------------------------------------


def write(directory: Path, name: str, payload: Any) -> None:
    directory.mkdir(parents=True, exist_ok=True)
    (directory / name).write_text(payload if isinstance(payload, str) else json.dumps(payload), encoding="utf-8")


def test_the_last_attempts_are_the_newest_handoffs_the_supervisor_named_for_the_slice(tmp_path):
    write(tmp_path, f"20261127T110000Z-{SLICE}.json", handoff(validations_failed=("oldest",)))
    write(tmp_path, f"20261127T120000Z-{SLICE}.json", handoff(validations_failed=("middle",)))
    write(tmp_path, f"20261127T130000Z-{SLICE}.json", handoff(validations_failed=("newest",)))
    write(tmp_path, f"20261127T140000Z-other-{SLICE}.json", handoff(slice_id=f"other-{SLICE}"))  # another slice
    write(tmp_path, f"{SLICE}.json", handoff())  # not a name the supervisor gives
    write(tmp_path, f"20261127T150000Z-{SLICE}.json.proofs", "not a handoff")

    attempts = repeat_failure.recent_attempts(tmp_path, SLICE)

    assert [item.handoff for item in attempts] == [f"20261127T130000Z-{SLICE}.json", f"20261127T120000Z-{SLICE}.json"]
    assert attempts[0].claimed_at == datetime(2026, 11, 27, 13, 0, 0, tzinfo=timezone.utc)
    assert [item.fingerprint.validations_failed for item in attempts if item.fingerprint] == [("newest",), ("middle",)]


def test_a_handoff_of_another_slice_with_the_same_file_name_is_skipped(tmp_path):
    # "fix.parser" and "fix-parser" both make the file name "<time>-fix-parser.json".
    write(tmp_path, f"20261127T110000Z-{SLICE}.json", handoff())
    write(tmp_path, f"20261127T120000Z-{SLICE}.json", handoff())
    write(tmp_path, f"20261127T130000Z-{SLICE}.json", handoff(slice_id="fix.parser"))

    attempts = repeat_failure.recent_attempts(tmp_path, SLICE)

    assert [item.handoff[:16] for item in attempts] == ["20261127T120000Z", "20261127T110000Z"]


def test_an_unreadable_latest_handoff_is_an_attempt_of_unknown_outcome(tmp_path):
    write(tmp_path, f"20261127T110000Z-{SLICE}.json", handoff())
    write(tmp_path, f"20261127T120000Z-{SLICE}.json", handoff())
    write(tmp_path, f"20261127T130000Z-{SLICE}.json", "{not json")

    attempts = repeat_failure.recent_attempts(tmp_path, SLICE)

    assert [item.fingerprint for item in attempts] == [None, fingerprint(handoff())]
    assert repeated(attempts, NOW) is None


@pytest.mark.parametrize(
    "name",
    ["20261399T999999Z", "２０２６１１２７T１３００００Z", "20261127T130000Z.json"],
    ids=["an impossible date", "non-ASCII digits", "not a claim time"],
)
def test_a_name_whose_claim_time_cant_be_read_is_never_an_error(tmp_path, name):
    write(tmp_path, f"20261127T110000Z-{SLICE}.json", handoff())
    write(tmp_path, f"20261127T120000Z-{SLICE}.json", handoff())
    write(tmp_path, f"{name}-{SLICE}.json", handoff())

    attempts = repeat_failure.recent_attempts(tmp_path, SLICE)

    if name == "20261399T999999Z":  # ASCII digits: a supervisor-shaped name, whose time is unknown
        assert attempts[0].handoff.startswith(name) and attempts[0].claimed_at is None
        assert repeated(attempts, NOW) is None
    else:  # not a name the supervisor gives, so not an attempt
        assert [item.handoff[:16] for item in attempts] == ["20261127T120000Z", "20261127T110000Z"]


def test_a_rejected_handoff_is_never_an_attempt(tmp_path):
    write(tmp_path, f"20261127T110000Z-{SLICE}.json", handoff())
    write(tmp_path, f"20261127T120000Z-{SLICE}.json.rejected-20261127T115900Z-other", handoff())
    write(tmp_path, f"20261127T130000Z-{SLICE}.json.rejected-20261127T115900Z-other", handoff())

    assert [item.handoff for item in repeat_failure.recent_attempts(tmp_path, SLICE)] == [f"20261127T110000Z-{SLICE}.json"]


def test_only_a_regular_file_is_an_attempt(tmp_path):
    # A directory named as the newest attempt would otherwise be an attempt of unknown outcome, and turn the check off.
    write(tmp_path, f"20261127T110000Z-{SLICE}.json", handoff())
    write(tmp_path, f"20261127T120000Z-{SLICE}.json", handoff())
    (tmp_path / f"20261127T130000Z-{SLICE}.json").mkdir()
    write(tmp_path.parent / "elsewhere", "target.json", handoff())
    os.symlink(tmp_path.parent / "elsewhere" / "target.json", tmp_path / f"20261127T140000Z-{SLICE}.json")

    attempts = repeat_failure.recent_attempts(tmp_path, SLICE)

    assert [item.handoff[:16] for item in attempts] == ["20261127T120000Z", "20261127T110000Z"]
    assert repeated(attempts, NOW) == fingerprint(handoff())


def test_a_file_the_watch_couldnt_rename_is_never_an_attempt(tmp_path):
    write(tmp_path, f"20261127T110000Z-{SLICE}.json", handoff())
    write(tmp_path, f"20261127T120000Z-{SLICE}.json", handoff())
    write(tmp_path, f"20261127T130000Z-{SLICE}.json", handoff(validations_failed=("planted",)))

    attempts = repeat_failure.recent_attempts(tmp_path, SLICE, untrusted={f"20261127T130000Z-{SLICE}.json"})

    assert [item.handoff[:16] for item in attempts] == ["20261127T120000Z", "20261127T110000Z"]


def test_no_handoff_directory_is_no_attempts(tmp_path):
    assert repeat_failure.recent_attempts(tmp_path / "missing", SLICE) == []


def git(repo: Path, *args: str, date: Optional[str] = None) -> str:
    env = dict(os.environ, GIT_AUTHOR_NAME="t", GIT_AUTHOR_EMAIL="t@example.invalid")
    env |= {"GIT_COMMITTER_NAME": "t", "GIT_COMMITTER_EMAIL": "t@example.invalid"}
    if date:
        env |= {"GIT_AUTHOR_DATE": date, "GIT_COMMITTER_DATE": date}
    return subprocess.run(["git", "-C", str(repo), *args], check=True, capture_output=True, text=True, env=env).stdout.strip()


@pytest.fixture
def repo(tmp_path) -> Path:
    root = tmp_path / "repo"
    root.mkdir()
    git(root, "init", "-q", "-b", "main")
    git(root, "commit", "-q", "--allow-empty", "-m", "first", date="2026-11-27T10:00:00+00:00")
    git(root, "commit", "-q", "--allow-empty", "-m", "second", date="2026-11-27T12:00:00+00:00")
    return root


def test_the_commit_an_attempt_ran_against_is_where_head_was_when_it_was_claimed(repo):
    first, second = git(repo, "rev-parse", "HEAD~1"), git(repo, "rev-parse", "HEAD")

    assert repeat_failure.head_at(repo, datetime(2026, 11, 27, 11, 0, 0, tzinfo=timezone.utc)) == first
    assert repeat_failure.head_at(repo, datetime(2026, 11, 27, 12, 0, 0, tzinfo=timezone.utc)) == second
    assert repeat_failure.head_at(repo, datetime(2026, 11, 28, 0, 0, 0, tzinfo=timezone.utc)) == second


def test_a_claim_before_heads_reflog_begins_has_no_known_commit(repo):
    assert repeat_failure.head_at(repo, datetime(2026, 11, 27, 9, 0, 0, tzinfo=timezone.utc)) is None


def test_without_a_reflog_no_commit_is_known(repo):
    for log in (repo / ".git/logs").rglob("*"):
        if log.is_file():
            log.unlink()
    assert repeat_failure.head_at(repo, datetime(2026, 11, 28, 0, 0, 0, tzinfo=timezone.utc)) is None
