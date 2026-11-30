"""Lane spans and metrics from real runs (SPEC-014 RA-LANE-009).

``run_lanes`` runs over a real repository with the scripted agent, telemetry in file mode, and
these tests read the spans and metrics files it leaves: the span tree (``boundroom.run``, then
``boundroom.lanes.run``, then a ``boundroom.lane`` per lane holding run_next's spans for its
slice, a child lane's under its parent's), the lane spans' attributes, and the lane metrics.
Lanes are ordered by what happened, never by time, as in the other run_lanes tests.
"""

from __future__ import annotations

import json
import os
from pathlib import Path
from typing import Any

import pytest

from automation.supervisor import lane_recovery
from automation.tests.run_lanes_fixtures import (
    Repo,
    isolate_environment,
    lane_root,
    make_repo,
    queue_document,
    run_lanes_over,
    slice_record,
)
from automation.tests.test_run_lanes_delegation import child, delegating_repo, plan
from automation.tests.test_run_lanes_proofs import LEXER, proving_repo

A, B, P = "a-slice", "b-slice", "parent"
REPLAYED = "git diff --check"  # a validation the supervisor replays itself
# What run_next records for one done slice with a replayed validation, in order (test_telemetry_spans.py).
SLICE_SPANS = [
    "boundroom.select",
    "boundroom.context",
    "boundroom.claim",
    "boundroom.agent_session",
    "boundroom.handoff.evaluate",
    "boundroom.validation.replay",
    "boundroom.decision",
    "boundroom.board.record",
]
# A child lane span's own attributes; Logfire adds its code.* and logfire.* ones beside them.
CHILD_KEYS = (
    "slice_id",
    "lane_kind",
    "child_id",
    "attempt_id",
    "parent_attempt_id",
    "outcome",
    "integration",
    "integration_outcome",
    "reason_code",
)


@pytest.fixture
def state(tmp_path, monkeypatch) -> Path:
    path = tmp_path / "state"
    isolate_environment(monkeypatch, path)
    return path.resolve()


def traced(tmp_path: Path) -> list[str]:
    return ["--telemetry", "file", "--telemetry-file-dir", str(tmp_path / "telemetry")]


def lines(tmp_path: Path, kind: str) -> list[dict]:
    (path,) = (tmp_path / "telemetry").glob(f"*.{kind}.jsonl")
    return [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines()]


class Tree:
    """The spans of one run, by id, with what sits under what."""

    def __init__(self, spans: list[dict]) -> None:
        self.spans = spans
        self.by_id = {span["span_id"]: span for span in spans}

    def named(self, name: str) -> list[dict]:
        return [span for span in self.spans if span["name"] == name]

    def one(self, name: str) -> dict:
        (span,) = self.named(name)
        return span

    def under(self, parent: dict) -> list[dict]:
        found = [span for span in self.spans if span["parent_span_id"] == parent["span_id"]]
        return sorted(found, key=lambda span: span["start_time_unix_nano"])

    def lane(self, slice_id: str) -> dict:
        (span,) = [span for span in self.named("boundroom.lane") if span["attributes"]["slice_id"] == slice_id]
        return span


def metrics(tmp_path: Path) -> dict[str, dict[tuple, Any]]:
    """Each instrument's final points, by their attributes: a counter's or gauge's value, a histogram's count."""
    found: dict[str, dict[tuple, Any]] = {}
    for line in lines(tmp_path, "metrics"):
        if line.get("live"):
            continue
        value = line["value"] if "value" in line else line["histogram"]["count"]
        found.setdefault(line["name"], {})[tuple(sorted(line["attributes"].items()))] = value
    return found


def live_active(tmp_path: Path) -> list[dict[str, int]]:
    """``boundroom.lanes.active`` at each live export of the run, in order: the lanes in flight by kind."""
    exports: dict[int, dict[str, int]] = {}
    for line in lines(tmp_path, "metrics"):
        if line.get("live") and line["name"] == "boundroom.lanes.active":
            exports.setdefault(line["time_unix_nano"], {})[line["attributes"]["kind"]] = line["value"]
    return [exports[moment] for moment in sorted(exports)]


def records(state: Path) -> dict[str, lane_recovery.AttemptRecord]:
    loaded = lane_recovery.read_records(lane_root(state))
    return {(item.child_id or item.slice_id): item for item in loaded if isinstance(item, lane_recovery.AttemptRecord)}


def two_lanes(tmp_path: Path, behaviours: dict[str, str]) -> Repo:
    document = queue_document(
        [
            slice_record(A, 10, allowed_paths=["docs/a/"], required_validations=[REPLAYED]),
            slice_record(B, 20, allowed_paths=["docs/b/"], required_validations=[REPLAYED]),
        ],
        max_lanes=2,
        integration_validations=["true"],
        handoff_timeout_seconds=600,
    )
    repo = make_repo(tmp_path / "case", document)
    repo.behave(behaviours)
    return repo


def test_two_lanes_at_once_each_hold_their_own_slices_spans_under_the_runs_lanes_span(tmp_path, state, monkeypatch):
    # B's runner starts while A's lane runs; A finishes first, so B lands by a merge.
    repo = two_lanes(tmp_path, {A: f"await:{B}.session;done", B: f"after:{A}=done;done"})
    outcome = run_lanes_over(repo, traced(tmp_path), monkeypatch)
    assert outcome.exit_code == 0, outcome.stderr
    found = records(state)

    tree = Tree(lines(tmp_path, "spans"))
    root = tree.one("boundroom.run")
    assert root["parent_span_id"] is None
    assert (root["attributes"]["entry"], root["attributes"]["exit_code"]) == ("run_lanes", 0)
    lanes = tree.one("boundroom.lanes.run")
    assert lanes["parent_span_id"] == root["span_id"]
    assert (lanes["attributes"]["ceiling"], lanes["attributes"]["exit_code"]) == (2, 0)
    assert [span["attributes"]["slice_id"] for span in tree.under(lanes)] == [A, B]
    assert {span["trace_id"] for span in tree.spans} == {root["trace_id"]}

    for slice_id in (A, B):
        lane = tree.lane(slice_id)
        held = tree.under(lane)
        assert [span["name"] for span in held] == SLICE_SPANS
        # Each of run_next's spans that names a slice names this lane's, however the two interleaved.
        assert {span["attributes"]["slice_id"] for span in held if "slice_id" in span["attributes"]} == {slice_id}
        assert lane["attributes"]["attempt_id"] == found[slice_id].attempt_id
        assert (lane["attributes"]["lane_kind"], lane["attributes"]["outcome"]) == ("slice", "done")
        assert lane["status"] == "UNSET"
    assert tree.lane(A)["attributes"]["integration"] == "fast_forward"
    assert (tree.lane(B)["attributes"]["integration"], tree.lane(B)["attributes"]["integration_outcome"]) == ("merge", "landed")
    # The two lanes were in flight together.
    assert tree.lane(B)["start_time_unix_nano"] < tree.lane(A)["end_time_unix_nano"]

    points = metrics(tmp_path)
    # The peak is the most lanes at once; the lanes running now read 0 once the run has ended.
    assert points["boundroom.lanes.peak"] == {(("kind", "slice"),): 2}
    assert points["boundroom.lanes.active"] == {(("kind", "child"),): 0, (("kind", "slice"),): 0}
    # While it lived, each lane that started or ended was exported live: A, then B beside it, then each ending.
    assert [export["slice"] for export in live_active(tmp_path)] == [1, 2, 1, 0]
    assert points["boundroom.lanes.admission"] == {(("result", "admitted"),): 2}
    assert points["boundroom.runs"] == {(("entry", "run_lanes"), ("outcome", "ok")): 1}
    sessions = points["boundroom.agent_session.duration"]
    assert [dict(key)["entry"] for key in sessions] == ["run_lanes"] and sum(sessions.values()) == 2
    assert points["boundroom.validation.replays"] == {(("entry", "run_lanes"), ("success", "true")): 2}

    # No span names where the lanes ran: the lane root is under the user's state directory.
    text = next((tmp_path / "telemetry").glob("*.spans.jsonl")).read_text(encoding="utf-8")
    assert str(state) not in text and str(lane_root(state)) not in text


def test_a_held_slice_is_counted_by_its_reason_at_each_admission(tmp_path, state, monkeypatch):
    # B overlaps A, so it waits for A's lane, then runs once A's has ended.
    document = queue_document(
        [slice_record(A, 10, allowed_paths=["docs/"]), slice_record(B, 20, allowed_paths=["docs/b/"])],
        max_lanes=2,
        integration_validations=["true"],
    )
    repo = make_repo(tmp_path / "case", document)
    outcome = run_lanes_over(repo, traced(tmp_path), monkeypatch)
    assert outcome.exit_code == 0, outcome.stderr

    admission = metrics(tmp_path)["boundroom.lanes.admission"]
    # The first admission starts A and holds B on A's paths; once A has ended, the next starts B.
    assert admission == {(("result", "admitted"),): 2, (("result", "overlap"),): 1}
    assert metrics(tmp_path)["boundroom.lanes.peak"] == {(("kind", "slice"),): 1}
    assert [export["slice"] for export in live_active(tmp_path)] == [1, 0, 1, 0]
    assert lane_recovery.read_run_marker(lane_root(state)) is None  # the run removed its marker as it ended


def test_a_failed_lane_at_a_ceiling_of_one_is_an_error_whose_reason_names_the_lane_root_by_its_label(
    tmp_path, state, monkeypatch
):
    repo = make_repo(tmp_path / "case", queue_document([slice_record(A, 10)]))
    repo.behave({A: "nohandoff"})  # exits 0 without a handoff
    outcome = run_lanes_over(repo, traced(tmp_path), monkeypatch)
    assert outcome.exit_code == 2

    tree = Tree(lines(tmp_path, "spans"))
    lane = tree.lane(A)
    assert lane["parent_span_id"] == tree.one("boundroom.lanes.run")["span_id"]
    assert tree.one("boundroom.lanes.run")["attributes"]["ceiling"] == 1
    assert {key: lane["attributes"][key] for key in ("outcome", "reason_code", "integration")} == {
        "outcome": "failed",
        "reason_code": "handoff_missing",
        "integration": "none",
    }
    assert (lane["status"], lane["status_description"]) == ("ERROR", "handoff_missing")
    assert [span["name"] for span in tree.under(lane)][-2:] == ["boundroom.decision", "boundroom.board.record"]
    # run_next's reason names the handoff it looked for, in the lane's worktree, under the user's state directory.
    decision = tree.one("boundroom.decision")
    assert decision["attributes"]["verdict"] == "failed"
    reason = decision["attributes"]["reason"]
    assert reason.startswith("Missing handoff artifact") and "<lane-root>/" in reason
    assert str(state) not in json.dumps(decision)


def test_a_delegating_parents_children_sit_under_its_lane_span(tmp_path, state, monkeypatch):
    repo = delegating_repo(tmp_path, {})
    # The two children run at once: lexer waits until parser's runner has started.
    repo.behave(
        {
            P: plan(child("lexer", "src/lexer/"), child("parser", "src/parser/")),
            f"{P}.lexer": f"await:{P}.parser.session;done",
        }
    )
    outcome = run_lanes_over(repo, traced(tmp_path), monkeypatch)
    assert outcome.exit_code == 0, outcome.stderr
    found = records(state)

    tree = Tree(lines(tmp_path, "spans"))
    parent = tree.lane(P)
    assert parent["parent_span_id"] == tree.one("boundroom.lanes.run")["span_id"]
    assert (parent["attributes"]["outcome"], parent["attributes"]["attempt_id"]) == ("done", found[P].attempt_id)
    children = [span for span in tree.under(parent) if span["name"] == "boundroom.lane"]
    assert sorted(span["attributes"]["child_id"] for span in children) == ["lexer", "parser"]
    for span in children:
        child_id = span["attributes"]["child_id"]
        integration = found[child_id].integration
        assert integration is not None
        assert {key: span["attributes"].get(key) for key in CHILD_KEYS} == {
            "slice_id": f"{P}.{child_id}",
            "lane_kind": "child",
            "child_id": child_id,
            "attempt_id": found[child_id].attempt_id,
            "parent_attempt_id": found[P].attempt_id,
            "outcome": "done",
            "integration": str(integration.method),
            "integration_outcome": "landed",
            "reason_code": None,
        }
        (session,) = tree.under(span)
        assert (session["name"], session["attributes"]["slice_id"], session["attributes"]["exit_code"]) == (
            "boundroom.agent_session",
            f"{P}.{child_id}",
            0,
        )
    # The parent's own slice spans are its, not its children's.
    assert {span["name"] for span in tree.under(parent)} >= {"boundroom.claim", "boundroom.decision"}

    points = metrics(tmp_path)
    assert points["boundroom.lanes.peak"] == {(("kind", "slice"),): 1, (("kind", "child"),): 2}
    assert max(export["child"] for export in live_active(tmp_path)) == 2  # both children ran at once
    # The parent's planning session and each child's.
    assert sum(points["boundroom.agent_session.duration"].values()) == 3


def test_a_parents_revision_session_has_its_own_session_span_under_the_parents_lane(tmp_path, state, monkeypatch):
    repo = delegating_repo(tmp_path, {})
    repo.behave(
        {
            P: plan(child("lexer", "src/lexer/"), child("old", "src/old/", depends_on=["lexer"]), revise_after=["lexer"]),
            f"{P}#revision": plan(child("grammar", "src/grammar/", depends_on=["lexer"])),
        }
    )
    outcome = run_lanes_over(repo, traced(tmp_path), monkeypatch)
    assert outcome.exit_code == 0, outcome.stderr

    tree = Tree(lines(tmp_path, "spans"))
    parent = tree.lane(P)
    sessions = [span for span in tree.named("boundroom.agent_session") if span["attributes"]["slice_id"] == P]
    planning, revision = sorted(sessions, key=lambda span: span["start_time_unix_nano"])
    assert planning["parent_span_id"] == revision["parent_span_id"] == parent["span_id"]
    assert (revision["attributes"].get("purpose"), revision["attributes"]["exit_code"]) == ("revision", 0)
    assert "purpose" not in planning["attributes"]
    assert revision["start_time_unix_nano"] > tree.lane(f"{P}.lexer")["end_time_unix_nano"]  # once lexer had landed
    # The planning session, the revision and each of the two children that ran.
    assert sum(metrics(tmp_path)["boundroom.agent_session.duration"].values()) == 4


def test_a_parents_manual_proof_session_has_its_own_session_span_under_the_parents_lane(tmp_path, state, monkeypatch):
    repo = proving_repo(tmp_path, {P: {"lane_plan": {"children": [LEXER]}}, f"{P}#proofs": "proofs:screenshot"})
    outcome = run_lanes_over(repo, traced(tmp_path), monkeypatch)
    assert outcome.exit_code == 0, outcome.stderr

    tree = Tree(lines(tmp_path, "spans"))
    parent = tree.lane(P)
    sessions = [span for span in tree.named("boundroom.agent_session") if span["attributes"]["slice_id"] == P]
    planning, proof = sorted(sessions, key=lambda span: span["start_time_unix_nano"])
    assert planning["parent_span_id"] == proof["parent_span_id"] == parent["span_id"]
    assert (proof["attributes"].get("purpose"), proof["attributes"]["exit_code"]) == ("proof", 0)
    assert proof["start_time_unix_nano"] > tree.lane(f"{P}.lexer")["end_time_unix_nano"]  # once lexer had landed
    # The planning session, the child's and the proof session.
    assert sum(metrics(tmp_path)["boundroom.agent_session.duration"].values()) == 3


def test_a_failed_child_and_its_parent_are_errors_with_the_childs_reason(tmp_path, state, monkeypatch):
    repo = delegating_repo(tmp_path, {})
    repo.behave({P: plan(child("lexer", "src/lexer/")), f"{P}.lexer": "exit:3"})
    outcome = run_lanes_over(repo, traced(tmp_path), monkeypatch)
    assert outcome.exit_code != 0

    tree = Tree(lines(tmp_path, "spans"))
    parent = tree.lane(P)
    (lexer,) = [span for span in tree.under(parent) if span["name"] == "boundroom.lane"]
    assert {key: lexer["attributes"].get(key) for key in ("outcome", "reason_code", "integration")} == {
        "outcome": "failed",
        "reason_code": "agent_exit_nonzero",
        "integration": "none",
    }
    assert (lexer["status"], lexer["status_description"]) == ("ERROR", "agent_exit_nonzero")
    (session,) = tree.under(lexer)
    assert (session["attributes"]["exit_code"], session["status_description"]) == (3, "agent_exit_nonzero")
    assert (parent["attributes"]["outcome"], parent["status"]) == ("failed", "ERROR")


def test_a_slice_refused_before_its_claim_has_a_lane_span_with_no_attempt(tmp_path, state, monkeypatch):
    repo = make_repo(tmp_path / "case", queue_document([slice_record(A, 10)]))
    (repo.root / "docs/README.md").write_text("edited\n", encoding="utf-8")  # inside the slice's scope: refused
    outcome = run_lanes_over(repo, traced(tmp_path), monkeypatch)
    assert outcome.exit_code == 2

    lane = Tree(lines(tmp_path, "spans")).lane(A)
    assert (lane["attributes"]["outcome"], lane["attributes"]["integration"], lane["status"]) == ("refused", "none", "UNSET")
    assert "attempt_id" not in lane["attributes"]


def test_an_interrupted_lane_span_ends_as_interrupted_inside_the_runs_spans(tmp_path, state, monkeypatch):
    repo = make_repo(tmp_path / "case", queue_document([slice_record(A, 10)], handoff_timeout_seconds=600))
    repo.behave({A: f"signal:{os.getpid()}"})
    outcome = run_lanes_over(repo, traced(tmp_path), monkeypatch)
    assert outcome.exit_code == 143

    tree = Tree(lines(tmp_path, "spans"))
    lane, lanes = tree.lane(A), tree.one("boundroom.lanes.run")
    assert lane["parent_span_id"] == lanes["span_id"]
    assert (lane["attributes"]["outcome"], lane["status"], lane["status_description"]) == ("interrupted", "ERROR", "interrupted")
    assert lane["attributes"]["attempt_id"] == records(state)[A].attempt_id
    assert lane["end_time_unix_nano"] <= lanes["end_time_unix_nano"]
    # The lane it stopped no longer runs once the run's flush reads the lanes in flight.
    assert metrics(tmp_path)["boundroom.lanes.active"] == {(("kind", "child"),): 0, (("kind", "slice"),): 0}
    # Removed once the interrupt handling had stopped the runner and recorded the slice.
    assert lane_recovery.read_run_marker(lane_root(state)) is None
