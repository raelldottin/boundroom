"""Lanes in the operator status (SPEC-014 RA-LANE-009).

``lane_status`` turns the lane root's facts and the queue into the report's ``lanes`` block, and is
judged by its return value. The shell is judged against real runs: a ``run_lanes`` process whose
two runners wait on a file the test writes, then one killed with ``kill -9``. The status must list
the running lanes and their worktrees, the held slice and, after the kill, the unreconciled
attempts, and must leave every file it can see as it was.
"""

from __future__ import annotations

import concurrent.futures
import contextlib
import dataclasses
import json
import os
import signal
import time
from pathlib import Path
from typing import Any, Optional

import pytest

from automation.supervisor import lane_recovery, operator_status
from automation.tests.run_lanes_fixtures import (
    QUEUE,
    Repo,
    controller_pid,
    isolate_environment,
    lane_root,
    make_repo,
    queue_document,
    run_lanes_in_a_process,
    slice_record,
)
from automation.tests.test_operator_status import snapshot

A, B, C = "a-slice", "b-slice", "c-slice"
NOW = "2026-11-29T00:00:00Z"
ROOT = Path("/state/boundroom/lanes/0123456789abcdef")


def attempt(slice_id: str, attempt_id: str, run_id: str = "run-1", **changes: Any) -> lane_recovery.AttemptRecord:
    record = lane_recovery.AttemptRecord(
        slice_id=slice_id,
        attempt_id=attempt_id,
        run_id=run_id,
        base_sha="a" * 40,
        worktree=ROOT / attempt_id,
        branch=f"boundroom/lane/{attempt_id}",
        integration_ref="refs/heads/main",
        started_at=NOW,
        recorded_head="a" * 40,
    )
    return dataclasses.replace(record, **changes)


def queue(*slices: dict) -> dict:
    return queue_document(list(slices))


def facts(*records: lane_recovery.LoadedAttempt, marker: Optional[lane_recovery.RunMarker] = None, alive: bool = False):
    existing = frozenset(item.worktree for item in records if isinstance(item, lane_recovery.AttemptRecord))
    return operator_status.LaneFacts(lane_root=ROOT, records=tuple(records), marker=marker, run_alive=alive, existing=existing)


START = "Sun Nov 29 08:00:00 2026"
MARKER = lane_recovery.RunMarker("run-1", 4242, NOW, START)


# --- the pure block ---------------------------------------------------------------------------------


class TestLaneStatus:
    def test_the_open_attempts_of_a_live_run_are_running_with_their_children_under_them(self):
        parent = attempt(A, "a-1")
        child = attempt(A, "a-1.lexer", parent_attempt_id="a-1", child_id="lexer")
        judged = attempt(B, "b-1", judgement=lane_recovery.Judgement("b" * 40, "done", NOW))
        done = attempt(C, "c-1", closure=lane_recovery.Closure("done", "landed", NOW))
        block = operator_status.lane_status(facts(parent, child, judged, done, marker=MARKER, alive=True), None)

        assert block["run"] == {"run_id": "run-1", "pid": 4242, "started_at": NOW, "process_start": START, "in_progress": True}
        assert block["unreconciled"] == [] and block["unreadable_records"] == [] and block["error"] is None
        # Running now: two slice lanes and one child lane; nothing for a person to do.
        assert (block["in_flight"], block["next_step"]) == ({"slice": 2, "child": 1}, "none")
        assert [(item["slice_id"], item["stage"]) for item in block["running"]] == [(A, "started"), (B, "judged")]
        (lexer,) = block["running"][0]["children"]
        assert lexer == {
            "slice_id": A,
            "child_id": "lexer",
            "parent_attempt_id": "a-1",
            "attempt_id": "a-1.lexer",
            "stage": "started",
            "started_at": NOW,
            "worktree": str(ROOT / "a-1.lexer"),
            "worktree_exists": True,
            "branch": "boundroom/lane/a-1.lexer",
        }
        assert block["running"][0]["worktree"] == str(ROOT / "a-1") and block["running"][1]["children"] == []

    def test_a_judged_child_no_longer_counts_as_running_though_its_record_stays_open(self):
        parent = attempt(A, "a-1")
        running = attempt(A, "a-1.lexer", parent_attempt_id="a-1", child_id="lexer")
        judged = attempt(
            A, "a-1.parser", parent_attempt_id="a-1", child_id="parser", judgement=lane_recovery.Judgement("b" * 40, "done", NOW)
        )
        block = operator_status.lane_status(facts(parent, running, judged, marker=MARKER, alive=True), None)
        assert block["in_flight"] == {"slice": 1, "child": 1}
        assert [item["child_id"] for item in block["running"][0]["children"]] == ["lexer", "parser"]  # both still listed

    def test_with_the_runs_process_gone_its_open_attempts_are_unreconciled(self):
        integrating = lane_recovery.Integration(lane_recovery.IntegrationMethod.MERGE, NOW)
        record = attempt(A, "a-1", judgement=lane_recovery.Judgement("b" * 40, "done", NOW), integration=integrating)
        block = operator_status.lane_status(facts(record, marker=MARKER, alive=False), None)
        assert block["running"] == []
        assert [(item["attempt_id"], item["stage"]) for item in block["unreconciled"]] == [("a-1", "integrating")]
        assert block["run"]["in_progress"] is False
        assert (block["in_flight"], block["next_step"]) == ({"slice": 0, "child": 0}, "recover")

    def test_an_attempt_another_run_left_is_unreconciled_even_while_a_run_is_live(self):
        block = operator_status.lane_status(facts(attempt(A, "a-0", run_id="run-0"), marker=MARKER, alive=True), None)
        assert block["running"] == [] and [item["attempt_id"] for item in block["unreconciled"]] == ["a-0"]
        assert block["next_step"] == "none"  # a run is live: recover only once it has stopped

    def test_with_no_marker_every_open_attempt_is_unreconciled_and_a_missing_worktree_says_so(self):
        record = attempt(A, "a-1")
        block = operator_status.lane_status(operator_status.LaneFacts(ROOT, None, (record,)), None)
        assert block["run"] is None
        (item,) = block["unreconciled"]
        assert item["worktree_exists"] is False

    @pytest.mark.parametrize(
        ("outcome", "stage"),
        [(lane_recovery.IntegrationOutcome.LANDED, "landed"), (lane_recovery.IntegrationOutcome.REFUSED, "integration_refused")],
    )
    def test_a_finished_integration_names_how_it_ended(self, outcome, stage):
        integration = lane_recovery.Integration(lane_recovery.IntegrationMethod.FAST_FORWARD, NOW, outcome, NOW)
        record = attempt(A, "a-1", judgement=lane_recovery.Judgement("b" * 40, "done", NOW), integration=integration)
        assert operator_status.attempt_stage(record) == stage

    def test_a_child_whose_parent_record_is_closed_is_listed_on_its_own(self):
        parent = attempt(A, "a-1", closure=lane_recovery.Closure("failed", "why", NOW))
        child = attempt(A, "a-1.lexer", parent_attempt_id="a-1", child_id="lexer")
        (item,) = operator_status.lane_status(facts(parent, child), None)["unreconciled"]
        assert (item["child_id"], item["parent_attempt_id"]) == ("lexer", "a-1") and "children" not in item

    def test_an_unreadable_record_is_listed_with_its_reason(self):
        unreadable = lane_recovery.UnreadableAttempt(ROOT / ".attempts" / "x.json", "not JSON")
        block = operator_status.lane_status(facts(unreadable), None)
        assert block["unreadable_records"] == [{"path": str(ROOT / ".attempts" / "x.json"), "error": "not JSON"}]

    def test_held_lists_the_slices_a_lane_in_flight_holds_back_and_nothing_waiting_for_a_free_lane(self):
        document = queue(
            slice_record(A, 10, status="in_progress", allowed_paths=["docs/a/"]),
            slice_record(B, 20, allowed_paths=["docs/a/sub/"]),  # overlaps A's lane
            slice_record(C, 30, allowed_paths=["docs/a/sub/x/"]),  # needs B's paths, which B holds
            slice_record("d-slice", 40, allowed_paths=["src/"]),  # free: waits only for a lane, so not listed
        )
        held = operator_status.lane_status(facts(attempt(A, "a-1")), document)["held"]
        assert held == [
            {"slice_id": B, "reason": "overlap", "held_by": A},
            {"slice_id": C, "reason": "overlap", "held_by": A},
        ]

    def test_an_exclusive_slice_is_held_by_a_lane_in_flight(self):
        document = queue(
            slice_record(A, 10, status="in_progress", allowed_paths=["docs/a/"]),
            slice_record(B, 20, allowed_paths=["src/"], exclusive=True),
        )
        held = operator_status.lane_status(facts(attempt(A, "a-1")), document)["held"]
        assert held == [{"slice_id": B, "reason": "exclusive", "held_by": A}]

    def test_with_no_open_lane_attempt_an_in_progress_slice_is_run_nexts_and_holds_nothing(self):
        document = queue(
            slice_record(A, 10, status="in_progress", allowed_paths=["docs/a/"]),
            slice_record(B, 20, allowed_paths=["docs/a/sub/"]),
        )
        assert operator_status.lane_status(facts(), document)["held"] == []

    def test_a_lane_root_that_cant_be_placed_is_the_blocks_error(self):
        block = operator_status.lane_status(operator_status.LaneFacts(error="cannot place the lane root"), None)
        assert (block["lane_root"], block["error"], block["running"], block["held"]) == (
            None,
            "cannot place the lane root",
            [],
            [],
        )

    def test_the_text_names_each_lane_its_worktree_and_what_to_do(self):
        parent = attempt(A, "a-1")
        child = attempt(A, "a-1.lexer", parent_attempt_id="a-1", child_id="lexer")
        left = attempt(B, "b-0", run_id="run-0")
        document = queue(slice_record(A, 10, status="in_progress"), slice_record(C, 30))
        block = operator_status.lane_status(facts(parent, child, left, marker=MARKER, alive=True), document)
        assert operator_status.render_lanes(block) == [
            "lanes: run run-1 in progress (pid 4242), 1 running now, 1 child lanes",
            f"- running: {A}, attempt a-1, started, worktree {ROOT / 'a-1'}",
            f"  - running: child lexer of {A}, attempt a-1.lexer, started, worktree {ROOT / 'a-1.lexer'}",
            f"- unreconciled: {B}, attempt b-0, started, worktree {ROOT / 'b-0'}",
            "  run 'run_lanes --reconcile' to resolve it once no run is in progress",
            f"- held: {C} (overlap, by {A})",
        ]

    def test_the_text_says_when_nothing_runs_and_when_the_lane_root_is_unknown(self):
        assert operator_status.render_lanes(operator_status.lane_status(facts(), None)) == ["lanes: no run_lanes run in progress"]
        unknown = operator_status.lane_status(operator_status.LaneFacts(error="no HOME"), None)
        assert operator_status.render_lanes(unknown) == ["lanes: unknown (no HOME)"]


@pytest.mark.parametrize("pid", [0, -1])
def test_a_pid_that_names_a_process_group_is_no_process(pid):
    assert lane_recovery.process_alive(pid) is False


def test_this_process_is_alive_and_one_that_cant_exist_is_not():
    assert lane_recovery.process_alive(os.getpid()) is True
    assert lane_recovery.process_alive(2**31 - 1) is False  # above any system's pid limit, so no reuse can make it live


def test_this_process_has_a_start_time_and_one_that_cant_exist_has_none():
    start = lane_recovery.process_start(os.getpid())
    assert start and start == lane_recovery.process_start(os.getpid())
    assert lane_recovery.process_start(2**31 - 1) is None and lane_recovery.process_start(0) is None


@pytest.mark.parametrize(
    ("recorded", "exists", "now", "live"),
    [
        (START, True, START, True),
        (START, True, "Mon Jan  5 00:00:00 2026", False),  # the pid now names another process
        (START, False, None, False),
        (START, True, None, True),  # the system wouldn't say: the pid alone decides, the cautious answer
        (None, True, "anything", True),  # a marker from before process_start
    ],
)
def test_a_marker_lives_only_while_its_pid_names_the_process_that_wrote_it(recorded, exists, now, live):
    marker = lane_recovery.RunMarker("run-1", 4242, NOW, recorded)
    assert lane_recovery.marker_live(marker, exists, now) is live


def test_this_processs_own_marker_reads_as_live_and_one_with_another_start_as_dead():
    me = lane_recovery.RunMarker("run-1", os.getpid(), NOW, lane_recovery.process_start(os.getpid()))
    assert lane_recovery.run_alive(me) is True
    assert lane_recovery.run_alive(dataclasses.replace(me, process_start="Thu Jan  1 00:00:00 1970")) is False


def test_a_lane_root_this_user_cant_read_is_the_blocks_error(tmp_path, monkeypatch):
    state = tmp_path / "state"
    isolate_environment(monkeypatch, state)
    repo = make_repo(tmp_path / "case", queue_document([slice_record(A, 10)]))
    root = operator_status.lane_workspace.lane_root(repo.root, dict(os.environ))
    lane_recovery.write_record(root, attempt(A, "a-1", worktree=root / "a-1"), new=True)
    root.chmod(0)
    try:
        lanes = operator_status.collect(repo.root, QUEUE, environ=dict(os.environ), operator_file=None)["lanes"]
    finally:
        root.chmod(0o700)
    assert lanes["lane_root"] == str(root) and lanes["error"].startswith("cannot read")
    assert (lanes["running"], lanes["unreconciled"]) == ([], [])


# --- the run marker ------------------------------------------------------------------------------------


def test_the_run_marker_is_written_read_and_removed_only_by_its_own_run(tmp_path):
    root = tmp_path / "lanes" / "id"
    lane_recovery.write_run_marker(root, MARKER)
    assert lane_recovery.read_run_marker(root) == MARKER
    lane_recovery.remove_run_marker(root, "another-run")
    assert lane_recovery.read_run_marker(root) == MARKER
    lane_recovery.remove_run_marker(root, "run-1")
    assert lane_recovery.read_run_marker(root) is None
    assert sorted(path.name for path in root.iterdir()) == []


@pytest.mark.parametrize(
    "text",
    [
        "not json",
        "[]",
        '{"run_id": "r"}',
        '{"run_id": "r", "pid": "12", "started_at": "t"}',
        '{"run_id": 1, "pid": 1, "started_at": "t"}',
    ],
)
def test_a_marker_that_isnt_one_reads_as_none(tmp_path, text):
    (tmp_path / lane_recovery.RUN_MARKER).write_text(text, encoding="utf-8")
    assert lane_recovery.read_run_marker(tmp_path) is None


# --- against real runs ---------------------------------------------------------------------------------


@pytest.fixture
def state(tmp_path, monkeypatch) -> Path:
    path = tmp_path / "state"
    isolate_environment(monkeypatch, path)
    return path.resolve()


def collect(repo: Repo) -> dict[str, Any]:
    return operator_status.collect(repo.root, QUEUE, environ=dict(os.environ), operator_file=None)


def wait_for(path: Path) -> None:
    """A barrier on what another process wrote, bounded so a broken test fails instead of hanging."""
    deadline = time.monotonic() + 120
    while not path.exists():
        assert time.monotonic() < deadline, f"{path} never appeared"
        time.sleep(0.02)


def wait_for_runners(state: Path, *slice_ids: str) -> None:
    """A barrier on the controller recording each slice's runner, which it does just after the runner starts.

    The runner's own ``.session`` file can appear first, so a snapshot taken then could see the
    controller's record write and blame the status for it.
    """
    deadline = time.monotonic() + 120
    while True:
        records = [r for r in lane_recovery.read_records(lane_root(state)) if isinstance(r, lane_recovery.AttemptRecord)]
        if {r.slice_id for r in records if r.runner is not None} >= set(slice_ids):
            return
        assert time.monotonic() < deadline, f"the controller never recorded the runners of {slice_ids}"
        time.sleep(0.02)


def lanes_repo(tmp_path: Path, behaviours: dict[str, str]) -> Repo:
    document = queue_document(
        [
            slice_record(A, 10, allowed_paths=["docs/a/"]),
            slice_record(B, 20, allowed_paths=["docs/b/"]),
            slice_record(C, 30, allowed_paths=["docs/a/c/"]),
        ],
        max_lanes=2,
        integration_validations=["true"],
        handoff_timeout_seconds=600,
    )
    repo = make_repo(tmp_path / "case", document)
    repo.behave(behaviours)
    return repo


def stop_runners(repo: Repo, *slice_ids: str) -> None:
    """Kill the runners a killed controller left behind, by their process groups."""
    for slice_id in slice_ids:
        with contextlib.suppress(ProcessLookupError, FileNotFoundError):
            os.killpg(int((repo.snapshots / f"{slice_id}.session").read_text(encoding="utf-8")), signal.SIGKILL)


def test_during_a_run_the_status_lists_its_lanes_and_the_held_slice_and_writes_nothing(tmp_path, state, capsys):
    release = "release"  # the snapshot file both runners wait for
    repo = lanes_repo(tmp_path, {A: f"await:{release};done", B: f"await:{release};done", C: "done"})
    # The run goes on in a process of its own while this thread reads the status.
    with concurrent.futures.ThreadPoolExecutor(max_workers=1) as pool:
        running_run = pool.submit(run_lanes_in_a_process, repo, [])
        try:
            wait_for(repo.snapshots / f"{A}.session")
            wait_for(repo.snapshots / f"{B}.session")
            wait_for_runners(state, A, B)
            before = snapshot(state, repo.root)
            status = collect(repo)
            code = operator_status.main(["--queue", QUEUE], repo_root=repo.root, environ=dict(os.environ), operator_file=None)
            text = capsys.readouterr().out
            assert snapshot(state, repo.root) == before, "the status wrote something"
        finally:
            (repo.snapshots / release).write_text("go\n", encoding="utf-8")
        finished = running_run.result()
    assert finished.returncode == 0, finished.stdout + finished.stderr

    assert code == 0
    lanes = status["lanes"]
    assert lanes["lane_root"] == str(lane_root(state)) and lanes["error"] is None
    assert lanes["run"]["in_progress"] is True
    assert lanes["run"]["pid"] == int(controller_pid(repo).read_text(encoding="utf-8"))
    assert lanes["unreconciled"] == [] and lanes["unreadable_records"] == []
    running = {item["slice_id"]: item for item in lanes["running"]}
    assert set(running) == {A, B}
    for item in running.values():
        assert item["stage"] == "started" and item["worktree_exists"] and Path(item["worktree"]).parent == lane_root(state)
    assert lanes["held"] == [{"slice_id": C, "reason": "overlap", "held_by": A}]
    # Two slices in_progress is a lane run's queue, not a broken one. (The fixture queue names no agent command.)
    assert {refusal["code"] for refusal in status["refusals"]} == {"active_slice", "no_agent_command"}
    assert status["slice_counts"] == {"in_progress": 2, "queued": 1}
    assert f"- running: {A}, attempt {running[A]['attempt_id']}, started, worktree {running[A]['worktree']}" in text
    assert f"- held: {C} (overlap, by {A})" in text

    after = collect(repo)["lanes"]
    assert (after["run"], after["running"], after["unreconciled"]) == (None, [], [])


def test_after_a_kill_the_status_lists_the_attempts_left_unreconciled(tmp_path, state, capsys):
    repo = lanes_repo(tmp_path, {})
    repo.behave({A: f"await:{B}.session;kill9:{controller_pid(repo)}", B: "sleep", C: "done"})
    try:
        killed = run_lanes_in_a_process(repo, [])
        assert killed.returncode == -9, killed.stdout + killed.stderr
        # The runners the killed controller left behind still run while the status reads.
        before = snapshot(state, repo.root)
        status = collect(repo)
        assert snapshot(state, repo.root) == before
    finally:
        stop_runners(repo, A, B)

    lanes = status["lanes"]
    assert lanes["run"]["in_progress"] is False  # the marker the killed run left names a process that is gone
    assert lanes["running"] == []
    assert sorted(item["slice_id"] for item in lanes["unreconciled"]) == [A, B]
    assert all(item["worktree_exists"] and item["stage"] == "started" for item in lanes["unreconciled"])
    assert operator_status.main(["--queue", QUEUE], repo_root=repo.root, environ=dict(os.environ), operator_file=None) == 0
    text = capsys.readouterr().out
    assert "lanes: no run_lanes run in progress" in text
    assert "run 'run_lanes --recover' to keep each lane's work at a checkpoint ref" in text
    assert status["lanes"]["next_step"] == "recover"


def test_a_repository_whose_lanes_never_ran_has_an_empty_lanes_block(tmp_path, state):
    repo = lanes_repo(tmp_path, {})
    lanes = collect(repo)["lanes"]
    assert lanes["error"] is None and lanes["run"] is None
    assert (lanes["running"], lanes["unreconciled"], lanes["held"]) == ([], [], [])
    assert not (state / "boundroom").exists(), "the status made the lane root"


def test_a_board_has_no_lanes_block(tmp_path, state):
    repo = lanes_repo(tmp_path, {})
    status = operator_status.collect(
        repo.root, QUEUE, board_dir=tmp_path / "board", overlay=tmp_path / "overlay.json", environ={}, operator_file=None
    )
    assert status["lanes"] is None


def test_the_json_status_shows_the_lanes_block_under_the_state_directory(tmp_path, state, capsys):
    repo = lanes_repo(tmp_path, {})
    operator_status.main(["--json", "--queue", QUEUE], repo_root=repo.root, environ=dict(os.environ), operator_file=None)
    lanes = json.loads(capsys.readouterr().out)["lanes"]
    assert set(lanes) == {
        "lane_root",
        "error",
        "run",
        "in_flight",
        "running",
        "unreconciled",
        "unreadable_records",
        "held",
        "next_step",
    }
    assert Path(lanes["lane_root"]).parent == state / "boundroom" / "lanes"
