"""The lane hardening slice: what RA-LANE-005 to 007 left open before a queue raises max_lanes or adds delegation.

1. ``run_next`` refuses a selected slice with ``delegation`` (exit 78, a dry run too); only ``run_lanes`` runs one.
2. No runner ``run_lanes`` starts, a lane's, a child lane's or a revision session's, can push.
3. A slice that changes a supervisor-owned path, other than its handoff and an uncommitted queue edit that leaves
   its verdict alone (``test_queue_edits.py``), is out of scope, under ``run_next``, ``run_lanes`` and for a
   child lane alike.
4. A delegating slice's manual proofs: ``test_run_lanes_proofs.py``.

And the integration conflict path, which lanes with disjoint paths can no longer reach (3 closed the
only way), tested on ``merge_no_ff`` with a real Git conflict.

Real Git, a real queue and lane root; the scripted agent is the only stand-in.
"""

from __future__ import annotations

import json
import os
import shlex
import shutil
import subprocess
from pathlib import Path

import pytest

from automation.supervisor import run_lanes, run_next, runner_profile
from automation.tests.run_lanes_fixtures import (
    QUEUE,
    Repo,
    git,
    isolate_environment,
    make_repo,
    queue_document,
    run_lanes_over,
    run_next_over,
    slice_record,
)

A, B, P = "a-slice", "b-slice", "parent"
OWNED_STATE = "automation/state/"
DELEGATION = {"max_children": 4, "max_lanes": 2, "child_timeout_seconds": 600}


@pytest.fixture
def state(tmp_path, monkeypatch) -> Path:
    path = tmp_path / "state"
    isolate_environment(monkeypatch, path)
    return path.resolve()


def repo_with(tmp_path: Path, *slices: dict, behaviours: dict, name: str = "case", **policy) -> Repo:
    policy.setdefault("handoff_timeout_seconds", 600)
    repo = make_repo(tmp_path / name, queue_document(list(slices), **policy))
    repo.behave(behaviours)
    return repo


def delegating(tmp_path: Path, behaviours: dict, **fields) -> Repo:
    record = slice_record(P, 10, allowed_paths=["src/"], max_files_changed=4, delegation=DELEGATION, **fields)
    repo = repo_with(tmp_path, record, behaviours=behaviours, max_lanes=2, integration_validations=["true"])
    repo.delegation = True
    return repo


def child(child_id: str, directory: str) -> dict:
    return {
        "child_id": child_id,
        "objective": "Do the part.",
        "allowed_paths": [directory],
        "depends_on": [],
        "max_files_changed": 1,
        "required_validations": [],
    }


# --- 1. run_next refuses a selected delegating slice -------------------------------------------------


@pytest.mark.parametrize("dry_run", [False, True], ids=["run", "dry-run"])
def test_run_next_refuses_a_selected_delegating_slice_with_78_and_changes_nothing(tmp_path, state, monkeypatch, dry_run):
    repo = repo_with(tmp_path, slice_record(P, 10, delegation=DELEGATION), behaviours={})
    before, head = repo.queue.read_text(encoding="utf-8"), repo.head()
    outcome = run_next_over(repo, ["--dry-run"] if dry_run else [], monkeypatch)

    assert outcome.exit_code == 78
    assert outcome.stderr.startswith(f"stop: slice {P} has delegation, so its runner may hand over a lane plan")
    assert "run_lanes" in outcome.stderr
    assert (outcome.stdout, outcome.reports, outcome.snapshots) == ("", [], {})  # no report, and no agent ran
    assert (outcome.queue_text, outcome.head) == (before, head)


def test_run_next_runs_a_queue_whose_delegating_slice_it_does_not_select(tmp_path, state, monkeypatch):
    # The delegating slice waits on the other, so run_next selects the other, as it always has.
    repo = repo_with(
        tmp_path,
        slice_record(A, 10),
        slice_record(P, 20, allowed_paths=["src/"], depends_on=[A], delegation=DELEGATION),
        behaviours={},
    )
    outcome = run_next_over(repo, ["--single-slice"], monkeypatch)

    assert outcome.exit_code == 0, outcome.stderr
    assert repo.statuses() == {A: "done", P: "queued"}
    assert [report["slice_id"] for report in outcome.reports] == [A]


def test_run_next_stops_with_78_when_the_next_slice_it_selects_delegates(tmp_path, state, monkeypatch):
    repo = repo_with(
        tmp_path,
        slice_record(A, 10),
        slice_record(P, 20, allowed_paths=["src/"], depends_on=[A], delegation=DELEGATION),
        behaviours={},
    )
    outcome = run_next_over(repo, ["--autonomous-limit", "2"], monkeypatch)

    assert outcome.exit_code == 78
    assert repo.statuses() == {A: "done", P: "queued"}  # the slice judged earlier keeps its verdict
    assert f"stop: slice {P} has delegation" in outcome.stderr


# --- 2. no runner run_lanes starts can push ---------------------------------------------------------


@pytest.fixture
def remote(tmp_path: Path) -> Path:
    """A bare remote, empty until something pushes to it."""
    path = tmp_path / "remote.git"
    subprocess.run(["git", "init", "-q", "--bare", str(path)], check=True)
    return path


def publishable(repo: Repo, remote: Path) -> None:
    """Configure *repo* as SPEC-014 warns: an origin, and push.autoSetupRemote with push.default=current."""
    git(repo.root, "remote", "add", "origin", str(remote))
    git(repo.root, "config", "push.autoSetupRemote", "true")
    git(repo.root, "config", "push.default", "current")


def pushes(repo: Repo, key: str) -> list[tuple[int, str]]:
    """The exit code and error of each push the agent tried as *key*: a bare ``git push``, then one to the remote's path."""
    return [(code, error) for code, error in json.loads((repo.snapshots / f"{key}.push").read_text(encoding="utf-8"))]


def remote_refs(remote: Path) -> list[str]:
    return git(remote, "for-each-ref", "--format=%(refname)").split()


def test_run_next_s_runner_can_still_push(tmp_path, state, monkeypatch, remote):
    # The control: the same agent and repository, under run_next, publishes its work both ways.
    repo = repo_with(tmp_path, slice_record(A, 10, allowed_paths=["docs/a/"]), behaviours={A: f"push:{remote}"})
    publishable(repo, remote)
    outcome = run_next_over(repo, [], monkeypatch)

    assert outcome.exit_code == 0, outcome.stderr
    assert [code for code, _ in pushes(repo, A)] == [0, 0]
    assert remote_refs(remote) == ["refs/heads/main", "refs/heads/pushed"]


@pytest.mark.parametrize("runner", ["the default profile", "no profile", "a custom profile"])
def test_a_lane_s_runner_cannot_push_and_its_prompt_says_so(tmp_path, state, monkeypatch, remote, runner):
    if runner == "no profile":  # the legacy mode variable alone: no settings file, only the environment
        monkeypatch.setenv("BOUNDROOM_CLAUDE_PERMISSION_MODE", "bypassPermissions")
    elif runner == "a custom profile":  # the operator's own settings file, which run_lanes doesn't rewrite
        settings = tmp_path / "mine.json"
        settings.write_text(json.dumps({"permissions": {"allow": ["Bash(git push)"]}}), encoding="utf-8")
        monkeypatch.setenv("BOUNDROOM_CLAUDE_PROFILE", "custom")
        monkeypatch.setenv("BOUNDROOM_CLAUDE_SETTINGS", str(settings))
    repo = repo_with(tmp_path, slice_record(A, 10, allowed_paths=["docs/a/"]), behaviours={A: f"push:{remote}"})
    repo.delegation = True  # so the agent keeps its prompt
    publishable(repo, remote)
    outcome = run_lanes_over(repo, [], monkeypatch)

    assert outcome.exit_code == 0, outcome.stderr
    bare, by_path = pushes(repo, A)
    assert bare[0] != 0 and 'push.default is "nothing"' in bare[1]
    assert by_path[0] != 0 and "/dev/null/boundroom-lane-no-push/" in by_path[1]
    assert remote_refs(remote) == []
    assert repo.statuses() == {A: "done"}  # the lane itself landed, by the supervisor's own integration
    prompt = (repo.snapshots / f"{A}.prompt").read_text(encoding="utf-8")
    assert "## No push\n\nThis run is a supervised lane (SPEC-014)." in prompt


def test_neither_a_child_lane_s_runner_nor_a_revision_session_can_push(tmp_path, state, monkeypatch, remote):
    repo = delegating(
        tmp_path,
        {
            P: {"lane_plan": {"children": [child("lexer", "src/lexer/"), child("old", "src/old/")], "revise_after": ["lexer"]}},
            f"{P}.lexer": f"push:{remote}",
            f"{P}#revision": f"push:{remote}",
        },
    )
    publishable(repo, remote)
    outcome = run_lanes_over(repo, [], monkeypatch)

    assert outcome.exit_code == 0, outcome.stderr
    for key in (f"{P}.lexer", f"{P}#revision"):
        assert [code != 0 for code, _ in pushes(repo, key)] == [True, True], key
        assert "## No push" in (repo.snapshots / f"{key}.prompt").read_text(encoding="utf-8")
    assert remote_refs(remote) == []
    assert repo.statuses() == {P: "done"}


# --- 2b. the push guard needs Git 2.46 (owner decision on #323, 2026-11-30) --------------------------


@pytest.mark.parametrize(
    ("output", "refused"),
    [
        ("git version 2.46.0", False),
        ("git version 2.54.0 (Apple Git-157)\n", False),
        ("git version 2.46.0.windows.1", False),
        ("git version 2.100.1", False),  # compared as numbers, not text
        ("git version 3.0", False),
        ("git version 2.45.2", True),
        ("git version 2.39.5 (Apple Git-154)", True),
        ("git version 1.99.9", True),
        ("", True),  # an unknown version fails closed
        ("not git at all", True),
    ],
)
def test_the_push_guard_refuses_a_git_older_than_2_46_or_one_it_cannot_read(output, refused):
    refusal = runner_profile.push_guard_refusal(output)
    if not refused:
        assert refusal is None
        return
    assert refusal is not None
    assert "needs Git 2.46 or later" in refusal
    assert "package manager" in refusal and "mise" in refusal


def old_git(tmp_path: Path, monkeypatch, version: str = "2.45.2", *, after: int = 0) -> None:
    """Put a ``git`` first on PATH that reports *version*, after *after* answers of 2.54.0, and runs the real Git otherwise."""
    real = shutil.which("git")
    assert real is not None
    directory = tmp_path / "old-git"
    directory.mkdir()
    script = directory / "git"
    count = shlex.quote(str(directory / "count"))
    script.write_text(
        '#!/bin/sh\nif [ "$1" = "--version" ]; then\n'
        f"  echo x >> {count}\n"
        f'  if [ "$(wc -l < {count})" -le {after} ]; then echo "git version 2.54.0"; else echo "git version {version}"; fi\n'
        f'  exit 0\nfi\nexec {shlex.quote(real)} "$@"\n',
        encoding="utf-8",
    )
    script.chmod(0o755)
    monkeypatch.setenv("PATH", f"{directory}{os.pathsep}{os.environ['PATH']}")


@pytest.mark.parametrize("dry_run", [False, True], ids=["run", "dry-run"])
def test_run_lanes_refuses_to_start_a_runner_on_git_older_than_2_46(tmp_path, state, monkeypatch, dry_run):
    repo = repo_with(tmp_path, slice_record(A, 10, allowed_paths=["docs/a/"]), behaviours={})
    old_git(tmp_path, monkeypatch)
    before, head = repo.queue.read_text(encoding="utf-8"), repo.head()
    outcome = run_lanes_over(repo, ["--dry-run"] if dry_run else [], monkeypatch)

    assert outcome.exit_code == 78, outcome.stderr
    assert outcome.stderr.startswith("stop: a lane's push guard needs Git 2.46 or later, and this Git is 2.45.2")
    assert "mise" in outcome.stderr
    assert (outcome.reports, outcome.snapshots) == ([], {})  # nothing claimed, and no runner started
    assert (outcome.queue_text, outcome.head) == (before, head)


def test_run_next_s_runner_still_starts_on_git_older_than_2_46(tmp_path, state, monkeypatch):
    # run_next's runner may push by design, so the push guard, and the Git it needs, isn't run_next's.
    repo = repo_with(tmp_path, slice_record(A, 10, allowed_paths=["docs/a/"]), behaviours={})
    old_git(tmp_path, monkeypatch)
    outcome = run_next_over(repo, [], monkeypatch)

    assert outcome.exit_code == 0, outcome.stderr
    assert repo.statuses() == {A: "done"}


def test_a_git_that_turns_old_after_the_start_check_fails_the_slice_and_starts_no_runner(tmp_path, state, monkeypatch):
    # The start check sees 2.54.0; the lane runner's own check then sees 2.45.2. The slice fails under the supervisor,
    # recorded in the queue and its attempt record, instead of the run stopping with the slice left in progress.
    repo = repo_with(tmp_path, slice_record(A, 10, allowed_paths=["docs/a/"]), behaviours={})
    old_git(tmp_path, monkeypatch, after=1)
    outcome = run_lanes_over(repo, [], monkeypatch)

    assert outcome.exit_code == 2, outcome.stderr
    assert repo.statuses() == {A: "failed"}
    (report,) = outcome.reports
    assert report["reason"].startswith("Supervisor error while running slice: a lane's push guard needs Git 2.46 or later")
    assert report["lane"]["worktree_kept"] is True
    assert outcome.snapshots == {}  # no runner started


def test_no_lane_runner_starts_on_git_older_than_2_46_whoever_starts_it(tmp_path, state, monkeypatch):
    # The check at the run's start is the one a person sees; this one, where every lane runner's environment is
    # built, holds for any caller that skipped it, before any command is handed out to run.
    repo = repo_with(tmp_path, slice_record(A, 10, allowed_paths=["docs/a/"]), behaviours={})
    old_git(tmp_path, monkeypatch)
    steps = run_next.agent_steps(
        repo_root=repo.root,
        queue_data={"policy": {"handoff_timeout_seconds": 60, "supervisor_owned_paths": [QUEUE]}},
        slice_record=slice_record(A, 10),
        prompt_text="prompt",
        context_bundle={},
        handoff_path=repo.root / "automation/handoffs/a.json",
        command_template="true",
        environ=dict(os.environ),
        lane=True,
    )
    with pytest.raises(runner_profile.ProfileRefused, match="needs Git 2.46 or later"):
        next(steps)
    plain = run_next.agent_steps(
        repo_root=repo.root,
        queue_data={"policy": {"handoff_timeout_seconds": 60, "supervisor_owned_paths": [QUEUE]}},
        slice_record=slice_record(A, 10),
        prompt_text="prompt",
        context_bundle={},
        handoff_path=repo.root / "automation/handoffs/a.json",
        command_template="true",
        environ=dict(os.environ),
    )
    assert next(plain).command == "true"  # run_next's runner, lane=False, starts as before
    plain.close()


# --- 3. a supervisor-owned path is out of scope -----------------------------------------------------


@pytest.mark.parametrize("entry", ["run_next", "run_lanes"])
def test_a_slice_that_writes_a_supervisor_owned_directory_without_its_handoff_fails(tmp_path, state, monkeypatch, entry):
    shared = OWNED_STATE + "notes.md"
    repo = repo_with(
        tmp_path,
        slice_record(A, 10, allowed_paths=["docs/a/"], max_files_changed=2),
        behaviours={A: f"shared:{shared}"},
        supervisor_owned_paths=[QUEUE, "automation/handoffs/", OWNED_STATE],
    )
    base = repo.head()
    outcome = (run_next_over if entry == "run_next" else run_lanes_over)(repo, [], monkeypatch)

    assert outcome.exit_code == 0, outcome.stderr
    assert repo.statuses() == {A: "failed"}
    (report,) = outcome.reports
    assert (report["decision"], report["dirty_paths_outside_scope"]) == ("stop_failed", [shared])
    assert report["reason"] == "Files changed outside the slice's allowed_paths were detected."
    if entry == "run_lanes":
        assert repo.head() == base  # a failed lane lands nothing


@pytest.mark.parametrize("entry", ["run_next", "run_lanes"])
def test_a_runner_that_edits_the_queue_file_fails(tmp_path, state, monkeypatch, entry):
    # run_next's claim writes the queue file, and the supervisor finds that the runner wrote it again.
    repo = repo_with(tmp_path, slice_record(A, 10, allowed_paths=["docs/a/"]), behaviours={A: "edit-queue"})
    outcome = (run_next_over if entry == "run_next" else run_lanes_over)(repo, [], monkeypatch)

    (report,) = outcome.reports
    assert (report["decision"], report["dirty_paths_outside_scope"]) == ("stop_failed", [QUEUE]), outcome.stderr
    assert repo.statuses()[A] == "failed"


def test_a_runner_that_edits_a_queue_file_already_dirty_fails(tmp_path, state, monkeypatch):
    # The first slice's verdict leaves the queue uncommitted, so it is dirty before the second runs: its
    # name alone wouldn't show the second runner's edit, but its contents do.
    repo = repo_with(
        tmp_path,
        slice_record(A, 10, allowed_paths=["docs/a/"]),
        slice_record(B, 20, allowed_paths=["docs/b/"]),
        behaviours={B: "edit-queue"},
    )
    outcome = run_next_over(repo, ["--autonomous-limit", "2"], monkeypatch)

    assert [report["slice_id"] for report in outcome.reports] == [A, B], outcome.stderr
    assert outcome.reports[0]["queue_status"] == "done"
    assert (outcome.reports[1]["decision"], outcome.reports[1]["dirty_paths_outside_scope"]) == ("stop_failed", [QUEUE])


def test_a_lane_runner_that_changes_the_repository_s_queue_policy_fails_its_slice(tmp_path, state, monkeypatch):
    # The queue is outside the lane's worktree, so no lane's own diff shows it; the supervisor reviews what changed.
    repo = repo_with(tmp_path, slice_record(A, 10, allowed_paths=["docs/a/"]), behaviours={A: "queue:policy"})
    base = repo.head()
    outcome = run_lanes_over(repo, [], monkeypatch)

    (report,) = outcome.reports
    assert (report["decision"], report["dirty_paths_outside_scope"]) == ("stop_failed", [QUEUE]), outcome.stderr
    assert report["queue_edits"] == {"notes": [], "protected": ["the queue's policy"]}
    assert repo.statuses()[A] == "failed" and repo.head() == base


def test_run_next_s_own_queue_write_is_not_held_against_the_slice(tmp_path, state, monkeypatch):
    repo = repo_with(tmp_path, slice_record(A, 10, allowed_paths=["docs/a/"]), behaviours={})
    outcome = run_next_over(repo, [], monkeypatch)
    (report,) = outcome.reports
    assert (report["queue_status"], report["dirty_paths_outside_scope"]) == ("done", [])
    assert git(repo.root, "status", "--porcelain", "--untracked-files=no") == f"M {QUEUE}"  # the write it made


def test_a_child_lane_that_writes_a_supervisor_owned_directory_fails_its_parent(tmp_path, state, monkeypatch):
    shared = OWNED_STATE + "notes.md"
    repo = delegating(
        tmp_path, {P: {"lane_plan": {"children": [child("lexer", "src/lexer/")]}}, f"{P}.lexer": f"shared:{shared}"}
    )
    document = json.loads(repo.queue.read_text(encoding="utf-8"))
    document["policy"]["supervisor_owned_paths"].append(OWNED_STATE)
    repo.queue.write_text(json.dumps(document, indent=2) + "\n", encoding="utf-8")
    git(repo.root, "commit", "-q", "-am", "own automation/state/")
    base = repo.head()
    outcome = run_lanes_over(repo, [], monkeypatch)

    assert repo.statuses() == {P: "failed"}
    (report,) = outcome.reports
    (item,) = report["delegation"]["children"]
    assert (item["child_id"], item["queue_status"], item["reason_code"]) == ("lexer", "failed", "stop_failed")
    assert repo.head() == base


# --- the integration conflict path -------------------------------------------------------------------
#
# Admission starts lanes, and children, together only when their allowed paths are disjoint, and the
# scope gate keeps each one's changes inside its paths and its own handoff: with 3 closed, no two can
# change one path. A conflict needs a branch two changes reached by different routes, as below.


@pytest.fixture
def diverged(tmp_path: Path) -> tuple[Path, str, dict[str, str]]:
    """A repository on main, and a commit on another branch, both changing notes.md since their fork."""
    environ = {key: value for key, value in os.environ.items() if not key.startswith("GIT_")}
    environ |= {"GIT_CONFIG_GLOBAL": os.devnull, "GIT_CONFIG_NOSYSTEM": "1", "GIT_AUTHOR_NAME": "t"}
    environ |= {"GIT_AUTHOR_EMAIL": "t@example.invalid", "GIT_COMMITTER_NAME": "t", "GIT_COMMITTER_EMAIL": "t@example.invalid"}
    root = tmp_path / "merge"

    def run(*args: str) -> str:
        return subprocess.run(["git", *args], cwd=root, env=environ, check=True, capture_output=True, text=True).stdout.strip()

    root.mkdir()
    run("init", "-q", "-b", "main")
    (root / "notes.md").write_text("base\n", encoding="utf-8")
    (root / "other.md").write_text("base\n", encoding="utf-8")
    run("add", "-A")
    run("commit", "-q", "-m", "base")
    run("checkout", "-q", "-b", "lane")
    (root / "notes.md").write_text("the lane's\n", encoding="utf-8")
    run("commit", "-q", "-am", "lane")
    lane = run("rev-parse", "HEAD")
    run("checkout", "-q", "main")
    (root / "notes.md").write_text("main's\n", encoding="utf-8")
    run("commit", "-q", "-am", "main")
    return root, lane, environ


def test_a_merge_that_conflicts_is_abandoned_and_returned(diverged):
    root, lane, environ = diverged
    head = git(root, "rev-parse", "HEAD")
    conflict = run_lanes.merge_no_ff(root, lane, "Merge slice x from lane y", environ)

    assert conflict is not None
    assert conflict.paths == ["notes.md"]
    assert "CONFLICT" in conflict.output and "notes.md" in conflict.output
    assert git(root, "rev-parse", "HEAD") == head  # nothing was merged
    assert git(root, "status", "--porcelain") == ""  # and nothing is left half-merged
    assert not (root / ".git" / "MERGE_HEAD").exists()


def test_a_merge_without_a_conflict_is_a_merge_commit_with_both_heads(diverged):
    root, _, environ = diverged
    subprocess.run(["git", "checkout", "-q", "-b", "other", "main~1"], cwd=root, env=environ, check=True)
    (root / "other.md").write_text("other's\n", encoding="utf-8")
    subprocess.run(["git", "commit", "-q", "-am", "other"], cwd=root, env=environ, check=True)
    other = git(root, "rev-parse", "HEAD")
    subprocess.run(["git", "checkout", "-q", "main"], cwd=root, env=environ, check=True)
    main = git(root, "rev-parse", "HEAD")

    assert run_lanes.merge_no_ff(root, other, "Merge slice x from lane y", environ) is None
    assert git(root, "log", "-1", "--format=%P|%s").split("|") == [f"{main} {other}", "Merge slice x from lane y"]
