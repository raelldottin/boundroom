"""Changes someone else makes to the queue file while a slice runs (owner decisions 1 on #323 and 3 of 2026-11-30).

A slice's own diff may never touch the queue file. A working-tree change to it made outside the slice's
commits, such as a person adding a slice, is allowed and noted in the decision report, unless it changes
what the running slice's verdict depends on: the queue's version and policy, the slice's own entry as the
claim wrote it, and the status of the slices it depends on. The supervisor's own status write lands on the
edited queue, keeping the edit.

Owner decision on #323 (2026-11-30): a noted change that doesn't change the run lets the run go on, selecting
further slices. A change that does, to a slice the run could still select (queued or in progress, before or
after the change) or to one such a slice depends on, to the slices' order, or one that leaves no valid queue,
resets the run: nothing more starts in it, and the next run reads the edited queue.

Also: what the supervisor's own validation replay writes isn't the runner's, and doesn't fail a lane.

The pure rules by their outputs, then run_next and run_lanes over real repositories with the scripted agent.
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest

from automation.supervisor import policy, run_next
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

A, B, D = "a-slice", "b-slice", "d-slice"


def queue(*entries: dict[str, Any], **policy_fields: Any) -> dict[str, Any]:
    """A queue valid against the schema and the integrity rules, as the supervisor's own writes leave it."""
    return queue_document(list(entries), supervisor_owned_paths=[QUEUE], **policy_fields)


def entry(slice_id: str, status: str = "queued", **fields: Any) -> dict[str, Any]:
    return slice_record(slice_id, 10, status=status) | fields


RUNNING = entry(A, "in_progress", depends_on=[D])
BEFORE = queue(RUNNING, entry(D, "done"), entry(B))


def changed(**edits: Any) -> dict[str, Any]:
    after = json.loads(json.dumps(BEFORE))
    for key, value in edits.items():
        after[key] = value
    return after


# --- the rules ---------------------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("after", "expected"),
    [
        (BEFORE, policy.QueueEdits()),
        (queue(RUNNING, entry(D, "done"), entry(B), entry("new")), policy.QueueEdits(notes=("slice new added",))),
        (queue(RUNNING, entry(D, "done")), policy.QueueEdits(notes=("slice b-slice removed",))),
        (queue(RUNNING, entry(D, "done"), entry(B, notes="later")), policy.QueueEdits(notes=("slice b-slice changed",))),
        # Another slice's contract changes nothing this slice is judged by: a note.
        (queue(RUNNING, entry(D, "done"), entry(B, allowed_paths=["."])), policy.QueueEdits(notes=("slice b-slice changed",))),
        (
            queue(RUNNING, entry(D, "done"), entry(B), max_lanes=8),
            policy.QueueEdits(protected=("the queue's policy",)),
        ),
        (changed(version=2), policy.QueueEdits(protected=("the queue's version",))),
        (
            queue(entry(A, "in_progress", depends_on=[D], allowed_paths=["."]), entry(D, "done"), entry(B)),
            policy.QueueEdits(protected=("slice a-slice's entry, which the claim wrote",)),
        ),
        (
            queue(entry(A, "done", depends_on=[D]), entry(D, "done"), entry(B)),
            policy.QueueEdits(protected=("slice a-slice's entry, which the claim wrote",)),
        ),
        (
            queue(entry(D, "done"), entry(B)),
            policy.QueueEdits(protected=("slice a-slice's entry, which the claim wrote",)),
        ),
        (
            queue(RUNNING, entry(D, "queued"), entry(B)),
            policy.QueueEdits(
                notes=("slice d-slice changed",),
                protected=("the status of slice d-slice, which slice a-slice depends on",),
            ),
        ),
        (None, policy.QueueEdits(protected=("the queue file wasn't a valid JSON queue",))),
    ],
    ids=[
        "unchanged",
        "slice added",
        "slice removed",
        "another slice's notes",
        "another slice's contract",
        "policy",
        "version",
        "own contract",
        "own status",
        "own entry removed",
        "dependency status",
        "not json",
    ],
)
def test_each_change_is_a_note_or_protected(after, expected):
    assert policy.review_queue_edits([(BEFORE, after)], A).report() == expected.report()


# A slice the run can no longer select, that nothing it could select depends on.
E = "e-slice"
SETTLED = queue(RUNNING, entry(D, "done"), entry(B), entry(E, "done"))


def settled(*slices: dict[str, Any], **policy_fields: Any) -> dict[str, Any]:
    return queue(*slices, **policy_fields)


@pytest.mark.parametrize(
    ("after", "resets"),
    [
        (SETTLED, ()),
        # Nothing the run could still select, nor anything such a slice depends on: the run goes on.
        (settled(RUNNING, entry(D, "done"), entry(B), entry(E, "done", notes="a person's note")), ()),
        (settled(RUNNING, entry(D, "done"), entry(B), entry(E, "failed")), ()),
        (settled(RUNNING, entry(D, "done"), entry(B), entry(E, "done"), entry("old", "done")), ()),
        (settled(RUNNING, entry(D, "done"), entry(B)), ()),
        (
            settled(RUNNING, entry(D, "done"), entry(B), entry(E, "blocked", entry_condition="later")),
            (),
        ),
        # A slice the run could still select, before or after the change: the run resets.
        (settled(RUNNING, entry(D, "done"), entry(B), entry(E, "done"), entry("new")), ("slice new added",)),
        (settled(RUNNING, entry(D, "done"), entry(B, notes="later"), entry(E, "done")), ("slice b-slice changed",)),
        (settled(RUNNING, entry(D, "done"), entry(B, priority=0), entry(E, "done")), ("slice b-slice changed",)),
        (settled(RUNNING, entry(D, "done"), entry(E, "done")), ("slice b-slice removed",)),
        (settled(RUNNING, entry(D, "done"), entry(B), entry(E, "queued")), ("slice e-slice changed",)),
        (settled(RUNNING, entry(D, "done"), entry(B, "done"), entry(E, "done")), ("slice b-slice changed",)),
        (
            settled(RUNNING, entry(D, "done"), entry(B), entry(E, "done"), entry("lane", "in_progress")),
            ("slice lane added",),
        ),
        # A slice a selectable slice depends on, by its entry before or after the change.
        (settled(RUNNING, entry(D, "done", notes="a person's note"), entry(B), entry(E, "done")), ("slice d-slice changed",)),
        (settled(RUNNING, entry(D, "done"), entry(B, depends_on=[E]), entry(E, "done")), ("slice b-slice changed",)),
        (
            settled(RUNNING, entry(D, "done"), entry(B, depends_on=[E]), entry(E, "done", notes="x")),
            ("slice b-slice changed", "slice e-slice changed"),
        ),
        # The running slice's own entry, the version and the policy, which also fail the slice.
        (
            settled(entry(A, "in_progress", depends_on=[D], notes="x"), entry(D, "done"), entry(B), entry(E, "done")),
            ("slice a-slice changed",),
        ),
        (settled(RUNNING, entry(D, "done"), entry(B), entry(E, "done"), max_lanes=2), ("the queue's policy",)),
        (dict(SETTLED, version=2), ("the queue's version",)),
        # Any new order, since order breaks ties and names the handoffs a later prompt quotes.
        (settled(RUNNING, entry(D, "done"), entry(E, "done"), entry(B)), ("the slices' order changed",)),
        # A file that is no queue at all, or no valid one.
        (None, ("the queue file wasn't a valid JSON queue",)),
        (settled(RUNNING, entry(D, "done"), entry(B), entry(E, "done", priority=-1)), ("the queue file isn't a valid queue",)),
        (
            settled(RUNNING, entry(D, "done"), entry(B), entry(E, "done"), entry(E, "done")),
            ("the slices' order changed", "the queue file isn't a valid queue"),
        ),
    ],
    ids=[
        "unchanged",
        "settled slice's notes",
        "settled slice's status",
        "settled slice added",
        "settled slice removed",
        "settled slice blocked",
        "queued slice added",
        "queued slice's notes",
        "queued slice's priority",
        "queued slice removed",
        "settled slice queued again",
        "queued slice marked done",
        "in-progress slice added",
        "dependency's notes",
        "new dependency",
        "new dependency changed",
        "running slice's entry",
        "policy",
        "version",
        "order",
        "not json",
        "not a valid queue",
        "duplicate slice",
    ],
)
def test_a_change_resets_the_run_only_when_it_changes_what_the_run_could_select(after, resets):
    assert policy.run_resets([(SETTLED, after)]) == resets
    assert policy.review_queue_edits([(SETTLED, after)], A).resets == resets


def test_every_change_in_the_run_counts_for_a_reset_and_each_is_listed_once():
    noted = settled(RUNNING, entry(D, "done"), entry(B), entry(E, "done", notes="x"))
    added = settled(RUNNING, entry(D, "done"), entry(B), entry(E, "done", notes="x"), entry("new"))
    undone = settled(RUNNING, entry(D, "done"), entry(B), entry(E, "done", notes="x"))
    assert policy.run_resets([(SETTLED, noted)]) == ()
    # A reset undone later still counts: the run may already have read the queue while it was there.
    assert policy.run_resets([(SETTLED, noted), (noted, added), (added, undone), (SETTLED, added)]) == (
        "slice new added",
        "slice new removed",
    )


def test_every_change_since_the_claim_counts_and_repeats_are_listed_once():
    added = queue(RUNNING, entry(D, "done"), entry(B), entry("new"))
    tampered = queue(RUNNING, entry(D, "done"), entry(B), entry("new"), max_lanes=2)
    restored = queue(RUNNING, entry(D, "done"), entry(B), entry("new"))
    edits = policy.review_queue_edits([(BEFORE, added), (added, tampered), (tampered, restored)], A)
    # A protected change undone later still counts: the slice ran while it was there.
    assert edits == policy.QueueEdits(
        notes=("slice new added",), protected=("the queue's policy",), resets=("slice new added", "the queue's policy")
    )
    assert edits.report() == {"notes": ["slice new added"], "protected": ["the queue's policy"]}


def decision(**fields: Any) -> policy.CompletionDecision:
    base: dict[str, Any] = {
        "queue_status": "done",
        "decision": "continue",
        "should_continue": True,
        "stop_reason": "",
        "next_slice_id": B,
        "recommended_next_slice": "",
        "required_validation_failures": [],
        "dirty_paths_outside_scope": [],
        "files_touched_outside_scope": [],
        "changed_file_count": 1,
    }
    return policy.CompletionDecision(**(base | fields))


def test_a_new_order_of_the_slices_is_a_note_that_resets_the_run():
    reordered = queue(entry(B), RUNNING, entry(D, "done"))
    assert policy.review_queue_edits([(BEFORE, reordered)], A) == policy.QueueEdits(
        notes=("the slices' order changed",), resets=("the slices' order changed",)
    )


def test_what_a_protected_change_touched_is_put_back_and_the_rest_kept():
    after = queue(
        entry(B, notes="edited"),
        entry(A, "in_progress", depends_on=[D], allowed_paths=["."]),
        entry(D, "queued"),
        entry("new"),
        max_lanes=8,
    )
    # The running slice goes back where it was: first, as no slice was before it.
    assert policy.restore_protected(after, BEFORE, A) == queue(RUNNING, entry(B, notes="edited"), entry(D, "done"), entry("new"))
    # Removed, it comes back too, among the slices that were there before it.
    removed = policy.restore_protected(queue(entry(D, "done"), entry(B)), queue(entry(D, "done"), RUNNING, entry(B)), A)
    assert [item["slice_id"] for item in removed["slices"]] == [D, A, B]
    assert policy.restore_protected(None, BEFORE, A) == BEFORE


def test_a_change_that_resets_the_run_stops_a_run_that_would_go_on_and_keeps_the_verdict():
    edits = policy.QueueEdits(notes=("slice new added", "slice e-slice changed"), resets=("slice new added",))
    stopped = policy.stop_for_queue_edits(decision(), edits, A)
    assert stopped == decision(
        decision="stop_for_review",
        should_continue=False,
        next_slice_id=None,
        stop_reason=(
            "The queue file was changed outside the supervisor while slice a-slice ran (slice new added), which changes "
            "what this run could start next; stop for human review before the run goes on, and the next run reads the "
            "edited queue."
        ),
    )
    for unchanged in (decision(should_continue=False, decision="stop"), decision(queue_status="failed", should_continue=False)):
        assert policy.stop_for_queue_edits(unchanged, policy.QueueEdits(notes=("x",), resets=("x",)), A) == unchanged
    assert policy.stop_for_queue_edits(decision(), policy.QueueEdits(), A) == decision()


def test_a_noted_change_that_changes_nothing_the_run_could_select_lets_the_run_go_on():
    # Owner decision on #323 (2026-11-30): a person's routine edit no longer stops the run.
    edits = policy.QueueEdits(notes=("slice e-slice changed",))
    assert policy.stop_for_queue_edits(decision(), edits, A) == decision()


# --- run_next and run_lanes --------------------------------------------------------------------------


@pytest.fixture
def state(tmp_path, monkeypatch) -> Path:
    path = tmp_path / "state"
    isolate_environment(monkeypatch, path)
    return path.resolve()


def repo_with(tmp_path: Path, *slices: dict, behaviours: dict, **fields: Any) -> Repo:
    extra = fields.pop("extra", None)
    fields.setdefault("handoff_timeout_seconds", 600)
    repo = make_repo(tmp_path / "case", queue_document(list(slices), **fields), extra_files=extra)
    repo.behave(behaviours)
    return repo


def queue_now(repo: Repo) -> dict[str, dict]:
    return {item["slice_id"]: item for item in json.loads(repo.queue.read_text(encoding="utf-8"))["slices"]}


ENTRIES = ["run_next", "run_lanes"]


def over(entry_point: str):
    return run_next_over if entry_point == "run_next" else run_lanes_over


@pytest.mark.parametrize("entry_point", ENTRIES)
def test_a_slice_added_while_a_slice_runs_is_kept_noted_and_stops_the_run_for_review(tmp_path, state, monkeypatch, entry_point):
    repo = repo_with(
        tmp_path,
        slice_record(A, 10, allowed_paths=["docs/a/"]),
        slice_record(B, 20, allowed_paths=["docs/b/"]),
        behaviours={A: "queue:add"},
    )
    outcome = over(entry_point)(repo, [], monkeypatch)

    assert outcome.exit_code == 0, outcome.stderr
    (report,) = outcome.reports  # B didn't start: the run stopped for review
    assert (report["slice_id"], report["queue_status"], report["decision"]) == (A, "done", "stop_for_review")
    assert report["queue_edits"] == {"notes": ["slice added-by-person added"], "protected": []}
    assert "changed outside the supervisor while slice a-slice ran (slice added-by-person added)" in report["reason"]
    # The final status write landed on the person's edit instead of overwriting it.
    assert {slice_id: item["status"] for slice_id, item in queue_now(repo).items()} == {
        A: "done",
        B: "queued",
        "added-by-person": "queued",
    }


@pytest.mark.parametrize("entry_point", ENTRIES)
def test_a_change_that_alters_nothing_the_run_could_start_is_noted_and_the_run_goes_on(tmp_path, state, monkeypatch, entry_point):
    # Owner decision on #323 (2026-11-30): a person's routine edit, here a note on a done slice no queued slice
    # depends on, no longer stops the run. The next slice is selected and runs in the same run.
    repo = repo_with(
        tmp_path,
        slice_record(E, 1, allowed_paths=["docs/e/"], status="done"),
        slice_record(A, 10, allowed_paths=["docs/a/"]),
        slice_record(B, 20, allowed_paths=["docs/b/"]),
        behaviours={A: f"queue:notes:{E}"},
    )
    outcome = over(entry_point)(repo, [], monkeypatch)

    assert outcome.exit_code == 0, outcome.stderr
    assert [report["slice_id"] for report in outcome.reports] == [A, B], outcome.stderr
    first, second = outcome.reports
    assert (first["queue_status"], first["queue_edits"]) == ("done", {"notes": [f"slice {E} changed"], "protected": []})
    assert first["decision"] != "stop_for_review" and "changed outside the supervisor" not in first["reason"]
    assert "queue_edits" not in second  # nothing changed while B ran
    assert run_next.QUEUE_CHANGED not in outcome.stderr
    assert {slice_id: item["status"] for slice_id, item in queue_now(repo).items()} == {E: "done", A: "done", B: "done"}
    assert queue_now(repo)[E]["notes"] == "edited by a person"  # the person's edit is kept


@pytest.mark.parametrize("entry_point", ENTRIES)
def test_a_change_to_a_slice_the_run_could_still_select_resets_the_run(tmp_path, state, monkeypatch, entry_point):
    # B is queued, so a note on it changes a slice the run could select: the run stops, and B waits for the next run.
    repo = repo_with(
        tmp_path,
        slice_record(A, 10, allowed_paths=["docs/a/"]),
        slice_record(B, 20, allowed_paths=["docs/b/"]),
        behaviours={A: f"queue:notes:{B}"},
    )
    outcome = over(entry_point)(repo, [], monkeypatch)

    assert outcome.exit_code == 0, outcome.stderr
    (report,) = outcome.reports
    assert (report["slice_id"], report["queue_status"], report["decision"]) == (A, "done", "stop_for_review")
    assert f"ran (slice {B} changed), which changes what this run could start next" in report["reason"]
    assert queue_now(repo)[B]["status"] == "queued"


@pytest.mark.parametrize("entry_point", ENTRIES)
def test_another_slice_s_notes_edited_while_a_slice_runs_is_a_note(tmp_path, state, monkeypatch, entry_point):
    repo = repo_with(
        tmp_path,
        slice_record(A, 10, allowed_paths=["docs/a/"]),
        slice_record(B, 20, allowed_paths=["docs/b/"]),
        behaviours={A: f"queue:notes:{B}"},
    )
    outcome = over(entry_point)(repo, ["--single-slice"], monkeypatch)

    (report,) = outcome.reports
    assert (report["queue_status"], report["queue_edits"]) == ("done", {"notes": [f"slice {B} changed"], "protected": []})
    assert queue_now(repo)[B]["notes"] == "edited by a person"


@pytest.mark.parametrize("entry_point", ENTRIES)
@pytest.mark.parametrize(
    ("behaviour", "protected"),
    [
        ("queue:policy", "the queue's policy"),
        ("queue:own", f"slice {A}'s entry, which the claim wrote"),
        (f"queue:status:{D}=failed", f"the status of slice {D}, which slice {A} depends on"),
    ],
    ids=["policy", "own entry", "dependency status"],
)
def test_a_change_the_verdict_depends_on_fails_the_slice(tmp_path, state, monkeypatch, entry_point, behaviour, protected):
    repo = repo_with(
        tmp_path,
        slice_record(D, 5, allowed_paths=["docs/d/"], status="done"),
        slice_record(A, 10, allowed_paths=["docs/a/"], depends_on=[D]),
        behaviours={A: behaviour},
    )
    base = repo.head()
    outcome = over(entry_point)(repo, [], monkeypatch)

    (report,) = outcome.reports
    assert (report["queue_status"], report["decision"]) == ("failed", "stop_failed"), outcome.stderr
    assert report["dirty_paths_outside_scope"] == [QUEUE]
    assert protected in report["queue_edits"]["protected"]
    after = queue_now(repo)
    assert after[A]["status"] == "failed"
    # Put back for the next run: the policy, the slice's own entry and its dependency's status, as the claim left them.
    assert json.loads(repo.queue.read_text(encoding="utf-8"))["policy"]["supervisor_owned_paths"] == [
        QUEUE,
        "automation/handoffs/",
    ]
    assert (after[A]["max_files_changed"], after[D]["status"]) == (1, "done")
    if entry_point == "run_lanes":
        assert repo.head() == base  # nothing landed


def test_a_change_another_lane_s_status_write_absorbed_still_fails_the_lane_it_protects(tmp_path, state, monkeypatch):
    # B changes A's entry, then fails before any verdict, so the only thing that sees the change before A is judged
    # is the status write recording B's failure. That write notes the change for A, so A still fails.
    repo = repo_with(
        tmp_path,
        slice_record(A, 10, allowed_paths=["docs/a/"]),
        slice_record(B, 20, allowed_paths=["docs/b/"]),
        behaviours={A: f"after:{B}=failed;done", B: f"await:{A}.session;queue:entry-exit:{A}"},
        max_lanes=2,
        integration_validations=["true"],
    )
    outcome = run_lanes_over(repo, [], monkeypatch)

    by_slice = {report["slice_id"]: report for report in outcome.reports}
    assert by_slice[B]["reason"].startswith("Agent command exited with code 3"), outcome.stderr
    assert (by_slice[A]["decision"], by_slice[A]["dirty_paths_outside_scope"]) == ("stop_failed", [QUEUE])
    assert f"slice {A}'s entry, which the claim wrote" in by_slice[A]["queue_edits"]["protected"]
    assert queue_now(repo)[A]["max_files_changed"] == 1  # what the change protected is put back for the next run


def test_a_slice_that_commits_the_queue_file_fails_however_benign_the_change(tmp_path, state, monkeypatch):
    # The slice's own diff may never touch an owned path, a queue edit or not (the commit is the slice's).
    repo = repo_with(
        tmp_path, slice_record(A, 10, allowed_paths=["docs/a/"], max_files_changed=2), behaviours={A: f"shared:{QUEUE}"}
    )
    outcome = run_lanes_over(repo, [], monkeypatch)
    (report,) = outcome.reports
    assert (report["decision"], report["dirty_paths_outside_scope"]) == ("stop_failed", [QUEUE])


def edit_queue_on(monkeypatch, status: str, change) -> None:
    """Change the queue file just before the supervisor's write of *status*, as a person might at that moment."""
    original = run_next.JsonQueue.set_status
    done: list[bool] = []

    def set_status(self, slice_record, new_status, reason="", handoff_path=None):
        if new_status == status and not done:
            done.append(True)
            document = json.loads(self.path.read_text(encoding="utf-8"))
            change(document)
            self.path.write_text(json.dumps(document, indent=2) + "\n", encoding="utf-8")
        return original(self, slice_record, new_status, reason, handoff_path)

    monkeypatch.setattr(run_next.JsonQueue, "set_status", set_status)


def add_slice(document: dict) -> None:
    document["slices"].append(dict(document["slices"][0], slice_id="added-by-person", status="queued"))


@pytest.mark.parametrize("entry_point", ENTRIES)
def test_a_change_as_a_slice_is_claimed_sends_it_back_to_queued_unrun(tmp_path, state, monkeypatch, entry_point):
    repo = repo_with(tmp_path, slice_record(A, 10, allowed_paths=["docs/a/"]), behaviours={})
    # The run's first write has nothing to compare with, so the change lands as the second slice is claimed.
    repo_two = repo_with(
        tmp_path / "two",
        slice_record(A, 10, allowed_paths=["docs/a/"]),
        slice_record(B, 20, allowed_paths=["docs/b/"]),
        behaviours={},
    )
    del repo
    calls: list[str] = []
    original = run_next.JsonQueue.set_status

    def set_status(self, slice_record, new_status, reason="", handoff_path=None):
        calls.append(f"{slice_record['slice_id']}={new_status}")
        if calls[-1] == f"{B}=in_progress":
            document = json.loads(self.path.read_text(encoding="utf-8"))
            add_slice(document)
            self.path.write_text(json.dumps(document, indent=2) + "\n", encoding="utf-8")
        return original(self, slice_record, new_status, reason, handoff_path)

    monkeypatch.setattr(run_next.JsonQueue, "set_status", set_status)
    flags = ["--autonomous-limit", "2"] if entry_point == "run_next" else []
    fields = {} if entry_point == "run_next" else {}
    del fields
    outcome = over(entry_point)(repo_two, flags, monkeypatch)

    statuses = {slice_id: item["status"] for slice_id, item in queue_now(repo_two).items()}
    assert statuses[B] == "queued" and "added-by-person" in statuses, outcome.stderr
    assert f"stop: the queue file changed outside the supervisor as slice {B} was claimed" in outcome.stderr
    assert not (repo_two.snapshots / f"{B}.session").exists()  # nothing ran


def note_settled_slice(document: dict) -> None:
    next(item for item in document["slices"] if item["slice_id"] == E)["notes"] = "edited by a person"


@pytest.mark.parametrize("entry_point", ENTRIES)
@pytest.mark.parametrize(("change", "resets"), [(add_slice, True), (note_settled_slice, False)], ids=["reset", "note"])
def test_a_change_between_slices_stops_the_run_only_when_it_resets_it(tmp_path, state, monkeypatch, entry_point, change, resets):
    repo = repo_with(
        tmp_path,
        slice_record(E, 1, allowed_paths=["docs/e/"], status="done"),
        slice_record(A, 10, allowed_paths=["docs/a/"]),
        slice_record(B, 20, allowed_paths=["docs/b/"]),
        behaviours={},
    )
    original = run_next.JsonQueue.set_status

    def set_status(self, slice_record, new_status, reason="", handoff_path=None):
        result = original(self, slice_record, new_status, reason, handoff_path)
        if (slice_record["slice_id"], new_status) == (A, "done"):  # just after A's verdict is written
            document = json.loads(self.path.read_text(encoding="utf-8"))
            change(document)
            self.path.write_text(json.dumps(document, indent=2) + "\n", encoding="utf-8")
        return result

    monkeypatch.setattr(run_next.JsonQueue, "set_status", set_status)
    outcome = over(entry_point)(repo, ["--autonomous-limit", "3"], monkeypatch)

    assert outcome.exit_code == 0, outcome.stderr
    if resets:
        assert [report["slice_id"] for report in outcome.reports] == [A]
        assert f"{run_next.QUEUE_CHANGED} What changed: slice added-by-person added." in outcome.stderr
        assert queue_now(repo)[B]["status"] == "queued"
    else:
        assert [report["slice_id"] for report in outcome.reports] == [A, B], outcome.stderr
        assert run_next.QUEUE_CHANGED not in outcome.stderr
        assert queue_now(repo)[B]["status"] == "done"
        assert queue_now(repo)[E]["notes"] == "edited by a person"


def test_a_slice_a_child_lane_adds_is_never_admitted_in_the_same_run(tmp_path, state, monkeypatch):
    lexer = {
        "child_id": "lexer",
        "objective": "Do the part.",
        "allowed_paths": ["src/lexer/"],
        "depends_on": [],
        "max_files_changed": 1,
        "required_validations": [],
    }
    parent = slice_record("parent", 10, allowed_paths=["src/"], max_files_changed=4)  # its children write two files
    parent["delegation"] = {"max_children": 2, "max_lanes": 1, "child_timeout_seconds": 600}
    repo = repo_with(
        tmp_path,
        parent,
        # The parser runs after the lexer, so the controller goes back to admission while the parent still waits.
        behaviours={
            "parent": {
                "lane_plan": {
                    "children": [lexer, dict(lexer, child_id="parser", allowed_paths=["src/parser/"], depends_on=["lexer"])]
                }
            },
            "parent.lexer": "queue:add",
        },
        max_lanes=2,
        integration_validations=["true"],
    )
    repo.delegation = True
    outcome = run_lanes_over(repo, [], monkeypatch)

    assert queue_now(repo)["added-by-person"]["status"] == "queued", outcome.stderr
    # Admission stopped: the slice was never claimed, so the claim's own check never had to send it back.
    assert run_next.QUEUE_CHANGED in outcome.stderr and "as slice added-by-person was claimed" not in outcome.stderr
    assert not (repo.snapshots / "added-by-person.session").exists()
    (report,) = outcome.reports
    assert report["slice_id"] == "parent"
    assert report["queue_edits"]["notes"] == ["slice added-by-person added"]


# --- what the supervisor's own validation replay writes ----------------------------------------------


@pytest.mark.parametrize("entry_point", ENTRIES)
def test_a_file_the_validation_replay_writes_does_not_fail_the_slice(tmp_path, state, monkeypatch, entry_point):
    # make architecture is replayed by the supervisor, after the slice is measured; it leaves a file Git sees.
    repo = repo_with(
        tmp_path,
        slice_record(A, 10, allowed_paths=["docs/a/"], required_validations=["make architecture"]),
        behaviours={},
        extra={"Makefile": "architecture:\n\techo built > replay-artifact.txt\n"},
    )
    outcome = over(entry_point)(repo, [], monkeypatch)

    (report,) = outcome.reports
    assert (report["queue_status"], report["dirty_paths_outside_scope"]) == ("done", []), outcome.stderr
    assert [(item["command"], item["success"]) for item in report["supervisor_validation_replays"]] == [
        ("make architecture", True)
    ]
    if entry_point == "run_lanes":
        assert git(repo.root, "ls-files", "replay-artifact.txt") == ""  # integration took commits only


def test_a_file_the_runner_leaves_uncommitted_still_fails_the_lane(tmp_path, state, monkeypatch):
    repo = repo_with(
        tmp_path,
        slice_record(A, 10, allowed_paths=["docs/a/"], required_validations=["make architecture"]),
        behaviours={A: "uncommitted"},
        extra={"Makefile": "architecture:\n\techo built > replay-artifact.txt\n"},
    )
    outcome = run_lanes_over(repo, [], monkeypatch)
    (report,) = outcome.reports
    assert report["reason"].startswith(f"Lane for slice {A} left uncommitted changes, which integration would drop: docs/a/")
    assert "replay-artifact.txt" not in report["reason"]
