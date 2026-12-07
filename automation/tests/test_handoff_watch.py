"""The handoff directory watch: a runner may add nothing there that a later run would read as a handoff.

Each test opens a window as ``run_next.agent_steps`` does around a runner, changes the directories as
a runner, a background process or the supervisor would, and closes it. The directories are real
ones under ``tmp_path``.
"""

from __future__ import annotations

import json
import os
import stat
import subprocess
from pathlib import Path
from typing import Optional

import pytest

from automation.supervisor import handoff_watch, policy, run_lanes, run_next
from automation.supervisor.handoff_watch import HandoffDirTampered, HandoffWatch

OWN = "20261127T120000Z-a.json"
EARLIER = "20261127T100000Z-b.json"
FORGED = "20300101T000000Z-b.json"


def handoff_text(slice_id: str = "b", **fields: object) -> str:
    return json.dumps({"slice_id": slice_id, "status": "failed"} | fields)


@pytest.fixture
def shared(tmp_path) -> Path:
    directory = tmp_path / "handoffs"
    directory.mkdir()
    (directory / EARLIER).write_text(handoff_text(), encoding="utf-8")
    return directory


def session(watch: HandoffWatch, directory: Path, name: str = OWN, *private: Path, who: str = "slice a"):
    return watch.begin(*private, expected=directory / name, who=who)


def rejected(directory: Path) -> list[str]:
    return sorted(path.name for path in directory.iterdir() if ".rejected-" in path.name)


# --- what a window flags ------------------------------------------------------------------------


def test_a_runner_that_writes_only_its_own_handoff_leaves_nothing(shared):
    watch = HandoffWatch(shared)
    window = session(watch, shared)
    (shared / OWN).write_text(handoff_text("a"), encoding="utf-8")

    assert watch.end(window) is None
    assert sorted(path.name for path in shared.iterdir()) == [EARLIER, OWN]


@pytest.mark.parametrize(
    ("name", "text"),
    [(FORGED, "{not json"), ("notes.json", handoff_text("c"))],
    ids=["named as an attempt, whatever it holds", "any name, holding a handoff's slice_id"],
)
def test_a_file_a_later_run_would_read_as_a_handoff_is_renamed_and_kept(shared, name, text):
    watch = HandoffWatch(shared)
    window = session(watch, shared)
    (shared / name).write_text(text, encoding="utf-8")

    error = watch.end(window)

    assert isinstance(error, HandoffDirTampered)
    (kept,) = rejected(shared)
    assert kept.startswith(f"{name}.rejected-") and not (shared / name).exists()
    assert (shared / kept).read_text(encoding="utf-8") == text  # kept as evidence, never deleted
    assert kept in str(error)


@pytest.mark.parametrize(
    "name",
    [".DS_Store", "Makefile", "x.json.swp", "x.json~", "package.json", ".config.json", "x.JSON"],
)
def test_a_file_no_run_reads_as_a_handoff_is_left_alone(shared, name):
    # HandoffIndex and repeat_failure read only *.json, and package.json and .config.json hold no slice_id.
    watch = HandoffWatch(shared)
    window = session(watch, shared)
    (shared / name).write_text('{"name": "x"}' if name.endswith(".json") else handoff_text(), encoding="utf-8")

    assert watch.end(window) is None
    assert (shared / name).exists() and rejected(shared) == []


def test_an_attempt_name_is_any_slice_id_the_supervisor_can_name_a_handoff_by():
    # make_handoff_filename keeps every character str.isalnum() accepts, so "café" names "<token>-café.json".
    name = policy.make_handoff_filename("café", "20261101T000000Z")
    assert handoff_watch.ATTEMPT_NAME.fullmatch(name)


def test_an_unusual_attempt_name_is_flagged_whatever_it_holds(shared):
    watch = HandoffWatch(shared)
    window = session(watch, shared)
    (shared / policy.make_handoff_filename("café", "20261101T000000Z")).write_text("not json", encoding="utf-8")

    assert watch.end(window) is not None


def test_the_names_that_count_are_the_ones_latest_attempt_reads():
    # policy.HandoffIndex.latest_attempt reads <token>-<slice>.json and its .recovered.json copy.
    assert handoff_watch.ATTEMPT_NAME.fullmatch(FORGED)
    assert handoff_watch.ATTEMPT_NAME.fullmatch(FORGED.replace(".json", ".recovered.json"))
    assert not handoff_watch.ATTEMPT_NAME.fullmatch(FORGED.replace(".json", ".plan-1.json"))
    assert handoff_watch.ATTEMPT_NAME.pattern.startswith(policy.HANDOFF_TOKEN_PATTERN)


def test_a_recovered_copy_a_runner_writes_is_flagged_whatever_it_holds(shared):
    watch = HandoffWatch(shared)
    window = session(watch, shared)
    (shared / FORGED.replace(".json", ".recovered.json")).write_text("{not json", encoding="utf-8")

    assert watch.end(window) is not None


def test_a_recovered_copy_the_supervisor_kept_before_the_run_is_its_starting_point(shared, tmp_path):
    # run_lanes --recover writes <name>.recovered.json with no runner running and no watch; the next run starts from it.
    lane = tmp_path / "lane"
    source = lane / "automation/handoffs" / EARLIER
    source.parent.mkdir(parents=True)
    source.write_text(handoff_text(), encoding="utf-8")
    kept = run_lanes.keep_evidence(shared.parent, lane, source, ".recovered")
    assert kept is not None and kept.name == EARLIER.replace(".json", ".recovered.json")

    watch = HandoffWatch(kept.parent)
    assert watch.between() is None
    window = session(watch, kept.parent)
    (kept.parent / OWN).write_text(handoff_text("a"), encoding="utf-8")
    assert watch.end(window) is None
    assert watch.between() is None and kept.exists()


def test_a_hidden_json_holding_a_slice_id_is_flagged(shared):
    # pathlib's glob("*.json") matches a name that starts with a dot from Python 3.12, so HandoffIndex reads it.
    watch = HandoffWatch(shared)
    window = session(watch, shared)
    (shared / ".x.json").write_text(handoff_text(timestamp="9999"), encoding="utf-8")

    assert watch.end(window) is not None
    assert rejected(shared) == [f".x.json.rejected-{Path(OWN).stem}"]


def test_an_editors_lock_link_whose_target_appears_later_is_flagged_then(shared, tmp_path):
    # Left alone while it dangles, it is looked at again every time: a process a runner left behind could
    # write its target, and HandoffIndex would read the link.
    watch = HandoffWatch(shared)
    watch.between()
    window = session(watch, shared)
    os.symlink("person@host.12345:1700000000", shared / ".#x.json")
    assert watch.end(window) is None

    (shared / "person@host.12345:1700000000").write_text(handoff_text(), encoding="utf-8")

    assert watch.between() is not None
    assert not (shared / ".#x.json").is_symlink()


def test_a_dangling_link_named_as_a_lock_but_not_shaped_like_one_is_flagged(shared, tmp_path):
    # An editor's lock points at user@host.pid; a path is a target someone can fill in later.
    watch = HandoffWatch(shared)
    window = session(watch, shared)
    os.symlink(tmp_path / "later.json", shared / ".#x.json")

    assert watch.end(window) is not None


def test_an_editors_dangling_lock_link_is_left_alone(shared):
    # Emacs locks a file it edits with a dangling link named .#<name>, here for a handoff a person opened.
    watch = HandoffWatch(shared)
    window = session(watch, shared)
    os.symlink("person@host.12345:1700000000", shared / f".#{EARLIER}")

    assert watch.end(window) is None
    assert (shared / f".#{EARLIER}").is_symlink()


def test_a_directory_is_left_alone(shared):
    watch = HandoffWatch(shared)
    window = session(watch, shared)
    (shared / f"{OWN}.proofs").mkdir()
    (shared / "20300101T000000Z-c.json").mkdir()

    assert watch.end(window) is None


def test_a_changed_earlier_handoff_is_renamed(shared):
    watch = HandoffWatch(shared)
    window = session(watch, shared)
    (shared / EARLIER).write_text(handoff_text(edited="by the runner"), encoding="utf-8")

    assert watch.end(window) is not None
    assert rejected(shared) == [f"{EARLIER}.rejected-{Path(OWN).stem}"]


def test_a_same_size_rewrite_with_its_time_put_back_is_a_change(shared):
    # The reviewer's probe: rewrite another slice's handoff in place, same size, then restore its mtime.
    watch = HandoffWatch(shared)
    window = session(watch, shared)
    earlier = shared / EARLIER
    before = earlier.stat()
    forged = handoff_text().replace('"failed"', '"FAILED"')
    assert len(forged) == before.st_size
    with open(earlier, "r+", encoding="utf-8") as handle:
        handle.write(forged)
    os.utime(earlier, ns=(before.st_atime_ns, before.st_mtime_ns))

    assert watch.end(window) is not None
    assert rejected(shared) == [f"{EARLIER}.rejected-{Path(OWN).stem}"]


def test_metadata_alone_is_no_change(shared, tmp_path):
    # A touch, a hard link and an extended attribute change a file's times, never its contents.
    watch = HandoffWatch(shared)
    window = session(watch, shared)
    os.utime(shared / EARLIER, ns=(1, 1))
    os.link(shared / EARLIER, tmp_path / "linked.json")
    setxattr = getattr(os, "setxattr", None)  # Linux; macOS has the xattr command instead
    if setxattr is not None:
        setxattr(shared / EARLIER, "user.boundroom.test", b"1")
    else:
        subprocess.run(["xattr", "-w", "com.apple.lastuseddate#PS", "x", str(shared / EARLIER)], check=False)

    assert watch.end(window) is None


def test_a_symbolic_link_is_renamed_whatever_it_points_at_now(shared, tmp_path):
    # What it points at can become a handoff later, outside any window: the supervisor never writes a link.
    watch = HandoffWatch(shared)
    window = session(watch, shared)
    (tmp_path / "elsewhere.json").write_text("{}", encoding="utf-8")
    os.symlink(tmp_path / "elsewhere.json", shared / "notes.json")

    assert watch.end(window) is not None
    assert (tmp_path / "elsewhere.json").exists()


def _case_insensitive(directory: Path) -> bool:
    probe = directory / "Case-Probe"
    probe.write_text("", encoding="utf-8")
    try:
        return (directory / "case-probe").exists()
    finally:
        probe.unlink()


def test_its_own_handoff_in_other_letter_case_is_its_own_on_a_case_insensitive_file_system(shared):
    watch = HandoffWatch(shared)
    window = session(watch, shared)
    other_case = OWN.replace("-a.json", "-A.json")
    (shared / other_case).write_text(handoff_text("a"), encoding="utf-8")

    error = watch.end(window)

    if _case_insensitive(shared):
        assert error is None
    else:  # a different file, which no run looks for under the name the supervisor gave it
        assert error is not None


def test_a_missing_directory_is_empty(tmp_path):
    watch = HandoffWatch(tmp_path / "missing")
    assert watch.end(session(watch, tmp_path / "missing")) is None


# --- the supervisor's own writes ----------------------------------------------------------------


def test_what_the_supervisor_wrote_meanwhile_is_not_flagged(shared):
    watch = HandoffWatch(shared)
    window = session(watch, shared)
    copied = shared / "20261127T110000Z-c.json"  # another lane's handoff, carried as it ended
    copied.write_text(handoff_text("c"), encoding="utf-8")
    watch.recorded(copied)
    watch.recorded(None)  # a copy that wasn't made

    assert watch.end(window) is None


def test_a_supervisor_written_file_a_runner_then_changes_is_flagged(shared):
    watch = HandoffWatch(shared)
    window = session(watch, shared)
    copied = shared / "20261127T110000Z-c.json"
    copied.write_text(handoff_text("c"), encoding="utf-8")
    watch.recorded(copied)
    copied.write_text(handoff_text("c", edited="by a runner"), encoding="utf-8")

    assert watch.end(window) is not None


@pytest.mark.parametrize("copy", ["carry", "child"])
def test_a_copy_is_the_supervisors_only_when_it_holds_the_source(tmp_path, copy):
    lane = tmp_path / "lane"
    source = lane / "automation/handoffs" / OWN
    source.parent.mkdir(parents=True)
    source.write_text(handoff_text("a"), encoding="utf-8")
    repo = tmp_path / "repo"
    target = repo / "automation/handoffs" / OWN
    target.parent.mkdir(parents=True)
    target.write_text(handoff_text("a", planted=True), encoding="utf-8")  # there first, so not copied over

    if copy == "carry":
        kept: Optional[Path] = run_lanes.carry_handoff(repo, lane, source, os.environ, drop_untracked=False)
    else:
        kept = run_lanes.keep_child_handoff(source, target.parent)

    assert kept is None  # not the supervisor's copy: a window still judges it
    target.write_text(source.read_text(encoding="utf-8"), encoding="utf-8")
    if copy == "carry":
        assert run_lanes.carry_handoff(repo, lane, source, os.environ, drop_untracked=False) == target
    else:
        assert run_lanes.keep_child_handoff(source, target.parent) == target


# --- who a detection fails ----------------------------------------------------------------------


def test_a_file_in_a_sessions_own_directory_fails_only_that_session(shared, tmp_path):
    first, second = tmp_path / "lane-x/handoffs", tmp_path / "lane-y/handoffs"
    first.mkdir(parents=True)
    second.mkdir(parents=True)
    watch = HandoffWatch(shared)
    x = session(watch, first, OWN, first, who="slice x")
    y = session(watch, second, OWN, second, who="slice y")
    (first / FORGED).write_text(handoff_text(), encoding="utf-8")

    error = watch.end(x)  # found while y still runs, and y isn't failed for it
    assert error is not None and "slice x" in str(error) and "slice y" not in str(error)
    assert watch.end(y) is None


def test_a_file_written_into_another_sessions_own_directory_fails_the_directorys_owner(shared, tmp_path):
    # Attribution by the directory's owner: which runner wrote it can't be told, but it is never read.
    first, second = tmp_path / "lane-x/handoffs", tmp_path / "lane-y/handoffs"
    first.mkdir(parents=True)
    second.mkdir(parents=True)
    watch = HandoffWatch(shared)
    x = session(watch, first, OWN, first, who="slice x")
    y = session(watch, second, OWN, second, who="slice y")
    (second / FORGED).write_text(handoff_text(), encoding="utf-8")  # x's runner, writing into y's worktree

    assert watch.end(x) is None
    assert watch.end(y) is not None
    assert rejected(second)


def test_a_file_in_the_shared_directory_fails_every_session_open_then_in_the_same_neutral_words(shared):
    watch = HandoffWatch(shared)
    x = session(watch, shared, "20261127T120000Z-x.json", who="slice x")
    y = session(watch, shared, "20261127T120000Z-y.json", who="slice y")
    (shared / FORGED).write_text(handoff_text(), encoding="utf-8")

    first, second = watch.end(x), watch.end(y)

    assert first is not None and second is not None
    for error in (first, second):
        assert "slice x" in str(error) and "slice y" in str(error)
        assert "appeared" in str(error) and "can't be told" in str(error)
    later = session(watch, shared, "20261127T130000Z-z.json", who="slice z")
    assert watch.end(later) is None  # opened after the detection


def test_a_window_opened_after_a_still_running_session_planted_a_file_doesnt_absorb_it(shared):
    watch = HandoffWatch(shared)
    x = session(watch, shared, "20261127T120000Z-x.json", who="slice x")
    (shared / FORGED).write_text(handoff_text(), encoding="utf-8")  # x's runner, still running
    y = session(watch, shared, "20261127T120100Z-y.json", who="slice y")

    assert watch.end(y) is not None  # y's window finds it, though it was there when y began
    assert watch.end(x) is not None
    assert not (shared / FORGED).exists()


def test_another_open_windows_handoff_is_not_flagged(shared):
    # A --handoff-dir outside the repository: every lane's runner writes its handoff there.
    watch = HandoffWatch(shared)
    x = session(watch, shared, "20261127T120000Z-x.json", who="slice x")
    y = session(watch, shared, "20261127T120000Z-y.json", who="slice y")
    (shared / "20261127T120000Z-y.json").write_text(handoff_text("y"), encoding="utf-8")

    assert watch.end(x) is None
    assert watch.end(y) is None


# --- between sessions ---------------------------------------------------------------------------


def test_a_file_that_appears_after_the_last_session_ended_is_found_before_the_next(shared):
    watch = HandoffWatch(shared)
    assert watch.between() is None  # the first look: what is there is the run's starting point
    window = session(watch, shared)
    (shared / OWN).write_text(handoff_text("a"), encoding="utf-8")
    assert watch.end(window) is None
    (shared / FORGED).write_text(handoff_text(), encoding="utf-8")  # a background process, after the runner exited

    stop = watch.between()

    assert stop is not None and stop.startswith("stop: ") and FORGED in stop and "slice a" in stop
    assert "a person or a tool editing the directory" in stop and "Nothing was claimed" in stop
    assert rejected(shared) and not (shared / FORGED).exists()
    assert watch.between() is None


def test_between_sessions_inside_a_claimed_slice_doesnt_say_nothing_was_claimed(shared):
    watch = HandoffWatch(shared)
    watch.between()
    (shared / FORGED).write_text(handoff_text(), encoding="utf-8")

    stop = watch.between(claimed=True)

    assert stop is not None and "Nothing was claimed" not in stop and "didn't start" in stop


def test_between_sessions_the_supervisors_own_writes_are_nothing(shared):
    watch = HandoffWatch(shared)
    watch.between()
    copied = shared / "20261127T110000Z-c.json"
    copied.write_text(handoff_text("c"), encoding="utf-8")
    watch.recorded(copied)

    assert watch.between() is None


def test_a_file_found_between_sessions_while_others_run_fails_them_too(shared):
    watch = HandoffWatch(shared)
    watch.between()
    running = session(watch, shared, "20261127T120000Z-x.json", who="slice x")
    (shared / FORGED).write_text(handoff_text(), encoding="utf-8")

    assert watch.between() is not None
    assert watch.end(running) is not None


# --- a directory that can't be listed -----------------------------------------------------------


@pytest.mark.skipif(os.geteuid() == 0, reason="root lists an unreadable directory")
def test_a_directory_a_runner_made_unlistable_fails_closed_and_keeps_its_baseline(shared):
    # The reviewer's probe: plant a file, chmod 000 the directory, and let end() see nothing.
    watch = HandoffWatch(shared)
    watch.between()
    window = session(watch, shared)
    (shared / FORGED).write_text(handoff_text(), encoding="utf-8")
    mode = stat.S_IMODE(shared.stat().st_mode)
    shared.chmod(0)
    try:
        error = watch.end(window)
    finally:
        shared.chmod(mode)

    assert error is not None and "couldn't be listed" in str(error) and str(shared) in str(error)
    stop = watch.between()
    assert stop is not None and stop.startswith("stop: ")
    # The baseline was kept, so only the planted file is new: the earlier handoff is never renamed.
    assert (shared / EARLIER).exists()
    assert rejected(shared) == [f"{FORGED}.rejected-between-sessions"]


@pytest.mark.skipif(os.geteuid() == 0, reason="root lists an unreadable directory")
def test_a_directory_that_cant_be_listed_at_the_start_stops_the_run(shared):
    mode = stat.S_IMODE(shared.stat().st_mode)
    shared.chmod(0)
    try:
        watch = HandoffWatch(shared)
        assert watch.between() is not None
    finally:
        shared.chmod(mode)


def test_a_directory_that_was_removed_is_no_finding(shared):
    # A removed directory removes evidence and adds none.
    watch = HandoffWatch(shared)
    window = session(watch, shared)
    (shared / EARLIER).unlink()
    shared.rmdir()

    assert watch.end(window) is None


# --- a file that can't be renamed ---------------------------------------------------------------


@pytest.mark.skipif(os.geteuid() == 0, reason="root renames in a read-only directory")
def test_a_file_that_cant_be_renamed_fails_closed_and_is_never_read(shared):
    watch = HandoffWatch(shared)
    window = session(watch, shared)
    (shared / FORGED).write_text(handoff_text(), encoding="utf-8")
    mode = stat.S_IMODE(shared.stat().st_mode)
    shared.chmod(0o555)
    try:
        error = watch.end(window)
    finally:
        shared.chmod(mode)

    assert error is not None
    assert "couldn't be renamed" in str(error) and "remove" in str(error) and FORGED in str(error)
    assert "Renamed" not in str(error)
    assert (shared / FORGED).exists()
    assert watch.untrusted() == {FORGED}
    later = session(watch, shared, "20261127T130000Z-c.json", who="slice c")
    assert watch.end(later) is None  # not counted twice
    # And nothing more starts in the run: every later look before a session says so.
    for claimed in (False, True):
        stop = watch.between(claimed=claimed)
        assert stop is not None and FORGED in stop and "starts nothing more" in stop


@pytest.mark.skipif(os.geteuid() == 0, reason="root renames in a read-only directory")
def test_between_sessions_a_file_that_cant_be_renamed_stops_the_run(shared):
    watch = HandoffWatch(shared)
    watch.between()
    (shared / FORGED).write_text(handoff_text(), encoding="utf-8")
    mode = stat.S_IMODE(shared.stat().st_mode)
    shared.chmod(0o555)
    try:
        stop = watch.between()
    finally:
        shared.chmod(mode)

    assert stop is not None and "couldn't be renamed" in stop and FORGED in stop
    assert watch.untrusted() == {FORGED}


# --- around a runner, in agent_steps ------------------------------------------------------------


def steps_over(tmp_path: Path, watch: HandoffWatch, shared: Path):
    """``agent_steps`` for slice a, its handoff in *shared*, and what it reported through on_result."""
    reported: list[run_next.RunnerResult] = []
    steps = run_next.agent_steps(
        repo_root=tmp_path,
        queue_data={"policy": {"handoff_timeout_seconds": 60, "supervisor_owned_paths": []}},
        slice_record={"slice_id": "a"},
        prompt_text="Do it.",
        context_bundle={},
        handoff_path=shared / OWN,
        command_template="true",
        environ=dict(os.environ),
        on_result=reported.append,
        watch=watch,
    )
    return steps, next(steps), reported


def test_a_tampering_runner_that_exits_keeps_its_exit_code_and_cost(tmp_path, shared):
    watch = HandoffWatch(shared)
    steps, launch, reported = steps_over(tmp_path, watch, shared)
    assert launch.env is not None
    Path(launch.env[run_next.RUNNER_RESULT_ENV]).write_text(
        json.dumps({"result": "", "total_cost_usd": 1.5, "num_turns": 3}), encoding="utf-8"
    )
    (shared / FORGED).write_text(handoff_text(), encoding="utf-8")

    with pytest.raises(HandoffDirTampered) as raised:
        steps.send(0)

    assert raised.value.exit_code == 0
    assert [(item.cost_usd, item.turns) for item in reported] == [(1.5, 3)]  # finished() ran
    assert rejected(shared)


def test_a_tampering_runner_that_timed_out_is_failed_for_the_tampering(tmp_path, shared):
    watch = HandoffWatch(shared)
    steps, _, _ = steps_over(tmp_path, watch, shared)
    (shared / FORGED).write_text(handoff_text(), encoding="utf-8")

    with pytest.raises(HandoffDirTampered) as raised:
        steps.throw(subprocess.TimeoutExpired("runner", 60))

    assert raised.value.exit_code is None
    assert isinstance(raised.value.__cause__, subprocess.TimeoutExpired)
    assert rejected(shared)


def test_an_interrupted_runner_still_has_what_it_planted_renamed(tmp_path, shared):
    watch = HandoffWatch(shared)
    steps, _, _ = steps_over(tmp_path, watch, shared)
    (shared / FORGED).write_text(handoff_text(), encoding="utf-8")

    with pytest.raises(KeyboardInterrupt):
        steps.throw(KeyboardInterrupt())

    assert rejected(shared) and not (shared / FORGED).exists()


def test_the_reason_code_is_registered():
    assert handoff_watch.TAMPERED == "handoff_dir_tampered"
