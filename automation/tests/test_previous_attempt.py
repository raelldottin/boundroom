"""A slice that is run again sees the latest handoff it left.

When a slice fails, blocks or is rejected, or its run is recovered and the slice queued again, the
handoff it left is still in the handoff directory. The context bundle used to look only at the handoffs of the
slice's dependencies and of earlier slices, so the new run could not see why the last one ended
as it did, and tended to repeat it. The bundle now carries the slice's own latest handoff in a
section of its own, ``previous_attempt``, beside the predecessor's ``previous_handoff``, and the
prompt shows it under its own heading.

A slice's own handoff is a file the supervisor named for it, ``<token>-<slice>.json`` from
``policy.make_handoff_filename``, whose payload names the slice too; the latest is the one with the
latest token, not the latest timestamp a runner wrote. Evidence copies (``.plan-N``, ``.recovered``),
a handoff named for another slice, a token later than the bundle's clock and the handoff of the run
the bundle is for are never its last attempt.

A slice with no handoff of its own gets exactly the bundle and prompt it got before, and the
lookup reads no handoff file more than once: the same index serves both lookups.
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

from automation.context import build_context as bc
from automation.supervisor import lane_plan, policy, run_next
from automation.tests import test_build_context
from automation.tests.test_build_context import NOW, expected_bundle, legacy_handoff, record, write

REPO_ROOT = Path(__file__).resolve().parents[2]
repo = test_build_context.repo

ATTEMPT = legacy_handoff(
    "T",
    status="failed",
    summary="make test failed: test_total expects 4, got 3.",
    files_touched=["src/t.py"],
    validations_passed=["git diff --check"],
    validations_failed=["make test"],
    residual_risks=["The off-by-one in total() is still there."],
    timestamp="2026-01-01T12:00:00Z",
)
ATTEMPT_SECTION = {
    "previous_attempt": {
        "slice_id": "T",
        "status": "failed",
        "summary": "make test failed: test_total expects 4, got 3.",
        "files_touched": ["src/t.py"],
        "validations_passed": ["git diff --check"],
        "validations_failed": ["make test"],
        "proof_level": "legacy-unknown",
        "missing_proof_levels": [],
        "contract_status_changes": [],
        "residual_risks": ["The off-by-one in total() is still there."],
        "recommended_next_slice": "",
        "recommended_next_reason": "",
        "repo_clean_status": "legacy-unknown",
        "git_mirror_status": "legacy-unknown",
        "timestamp": "2026-01-01T12:00:00Z",
    },
    "previous_attempt_summary": (
        "- The latest handoff this slice left, at `2026-01-01T12:00:00Z`, reported `failed`.\n"
        "- make test failed: test_total expects 4, got 3.\n"
        "- Files touched: `src/t.py`\n"
        "- Validations passed: `git diff --check`\n"
        "- Validations failed: `make test`\n"
        "- Proof level: `legacy-unknown`\n"
        "- Residual risks: The off-by-one in total() is still there.\n"
        "- Repo clean status: `legacy-unknown`\n"
        "- Git mirror status: `legacy-unknown`"
    ),
}
PRE_ATTEMPT_KEYS = [
    "generated_at",
    "policy_sentence",
    "repo",
    "slice",
    "queue",
    "validation_ownership",
    "previous_handoff",
    "previous_handoff_summary",
    "execution_constraints",
    "handoff_template",
    "documents",
]


def handoff_dir(repo: Path) -> Path:
    return repo / "automation/handoffs"


def put(repo: Path, name: str, document: Any) -> None:
    write(handoff_dir(repo) / name, document if isinstance(document, str) else json.dumps(document))


def bundle_of(repo: Path, **kwargs: Any) -> dict[str, Any]:
    return bc.build_context_bundle(
        repo_root=repo,
        queue_path=repo / "automation/queue/slices.json",
        handoff_dir=handoff_dir(repo),
        slice_id="T",
        now=lambda: NOW,
        **kwargs,
    )


# --- the bundle -----------------------------------------------------------------------------------


def test_a_slice_run_again_sees_its_own_last_attempt_beside_the_previous_slices_handoff(repo):
    put(repo, "20260101T120000Z-T.json", ATTEMPT)

    bundle = bundle_of(repo)

    # The predecessor's handoff is still there, unchanged; the attempt is a section of its own.
    assert bundle == expected_bundle(repo) | ATTEMPT_SECTION
    assert list(bundle) == [
        *PRE_ATTEMPT_KEYS[:8],
        "previous_attempt",
        "previous_attempt_summary",
        *PRE_ATTEMPT_KEYS[8:],
    ]


def test_of_several_attempts_the_latest_is_shown(repo):
    put(repo, "20260101T120000Z-T.json", ATTEMPT)
    put(
        repo,
        "20260102T000000Z-T.json",
        legacy_handoff("T", status="blocked", summary="Needs a key.", timestamp="2026-01-02T00:00:00Z"),
    )

    attempt = bundle_of(repo)["previous_attempt"]

    assert (attempt["status"], attempt["summary"]) == ("blocked", "Needs a key.")


def test_a_slice_without_a_handoff_of_its_own_gets_the_bundle_it_got_before(repo):
    # A later slice's handoff, and a file that names T but is no handoff, are not T's last attempt.
    put(repo, "20260101T120000Z-Q.json", legacy_handoff("Q", status="failed", validations_failed=["make q"]))
    put(repo, "20260101T130000Z-T.json", {"slice_id": "T", "summary": "not a handoff", "timestamp": "2099-01-01T00:00:00Z"})

    bundle = bundle_of(repo)

    assert bundle == expected_bundle(repo)
    assert list(bundle) == PRE_ATTEMPT_KEYS


def test_the_bundle_reads_each_handoff_file_once(repo, monkeypatch):
    put(repo, "20260101T120000Z-T.json", ATTEMPT)
    put(repo, "20260101T130000Z-Q.json", legacy_handoff("Q"))
    handoffs = str(handoff_dir(repo))
    opened: list[str] = []
    load_json = policy.load_json

    def counting_load_json(path: Path) -> Any:
        if str(path).startswith(handoffs):
            opened.append(Path(path).name)
        return load_json(path)

    monkeypatch.setattr(policy, "load_json", counting_load_json)

    bundle = bundle_of(repo)

    assert bundle["previous_attempt"]["status"] == "failed"
    assert sorted(opened) == ["20260101T000000Z-P.json", "20260101T120000Z-T.json", "20260101T130000Z-Q.json"]


# --- which handoff is the slice's own ----------------------------------------------------------------


def test_the_latest_is_chosen_by_the_token_the_supervisor_named_it_with_not_the_timestamp_inside(repo):
    put(repo, "20260101T120000Z-T.json", legacy_handoff("T", summary="earlier run", timestamp="2026-01-09T00:00:00Z"))
    put(repo, "20260101T130000Z-T.json", legacy_handoff("T", summary="later run", timestamp="2026-01-01T00:00:00Z"))

    assert bundle_of(repo)["previous_attempt"]["summary"] == "later run"


def test_a_handoff_another_slices_runner_wrote_in_this_slices_name_is_not_its_last_attempt(repo):
    # Q's runner wrote, at the path the supervisor gave Q, a handoff naming T with a far-future timestamp.
    put(repo, "20260101T130000Z-Q.json", legacy_handoff("T", summary="spoofed", timestamp="2999-01-01T00:00:00Z"))

    assert bundle_of(repo) == expected_bundle(repo)

    put(repo, "20260101T120000Z-T.json", ATTEMPT)
    assert bundle_of(repo)["previous_attempt"] == ATTEMPT_SECTION["previous_attempt"]


def test_a_file_named_for_the_slice_with_a_token_after_the_bundles_clock_is_not_its_last_attempt(repo):
    put(repo, "20260101T120000Z-T.json", ATTEMPT)
    put(repo, "29991231T235959Z-T.json", legacy_handoff("T", summary="from the future", timestamp="2999-12-31T23:59:59Z"))

    assert bundle_of(repo)["previous_attempt"] == ATTEMPT_SECTION["previous_attempt"]


def test_evidence_copies_beside_the_handoffs_are_not_the_slices_last_attempt(repo):
    # run_lanes keeps a revised plan as <name>.plan-N.json and a recovered attempt's handoff as <name>.recovered.json.
    for name in ("20260101T120000Z-T.plan-1.json", "20260101T120000Z-T.recovered.json", "x20260101T120000Z-T.json"):
        put(repo, name, legacy_handoff("T", status="failed", summary=name))

    assert bundle_of(repo) == expected_bundle(repo)


def test_the_handoff_of_the_run_the_bundle_is_for_is_not_its_last_attempt(repo):
    # A revision or proof session's bundle is built while the run's own handoff, its current plan, is in place.
    put(repo, "20260101T120000Z-T.json", ATTEMPT)
    put(repo, "20260101T130000Z-T.json", legacy_handoff("T", summary="the current plan"))

    bundle = bundle_of(repo, running_handoff=handoff_dir(repo) / "20260101T130000Z-T.json")

    assert bundle == expected_bundle(repo) | ATTEMPT_SECTION
    assert bundle_of(repo, running_handoff=handoff_dir(repo) / "20260101T120000Z-T.json")["previous_attempt"]["summary"] == (
        "the current plan"
    )


def test_a_done_attempt_is_shown_as_one_the_supervisor_did_not_accept(repo):
    # Recovery queues a slice again when its done run's head didn't land; the runner must not take the work as present.
    put(repo, "20260101T120000Z-T.json", legacy_handoff("T", summary="Added total().", files_touched=["src/t.py"]))

    assert bundle_of(repo)["previous_attempt_summary"] == (
        "- The latest handoff this slice left, at `2026-01-01T00:00:00Z`, reported `done`.\n"
        "- That run reported `done`, but the slice is queued again, so the supervisor didn't accept it: "
        "don't assume its changes are in your tree, and check what is there before you build on them.\n"
        "- Added total().\n"
        "- Files touched: `src/t.py`\n"
        "- Proof level: `legacy-unknown`\n"
        "- Repo clean status: `legacy-unknown`\n"
        "- Git mirror status: `legacy-unknown`"
    )


def test_the_attempt_summary_lists_every_field_present():
    attempt = bc.compact_handoff(ATTEMPT)
    assert attempt is not None

    assert bc.render_previous_attempt_summary(attempt) == ATTEMPT_SECTION["previous_attempt_summary"]


# --- the prompt -----------------------------------------------------------------------------------


def shipped(name: str) -> str:
    return (REPO_ROOT / "automation/prompts" / name).read_text(encoding="utf-8")


def prompt_with(tmp_path: Path, slice_template: str, repo: Path, bundle: dict[str, Any]) -> str:
    """The prompt run_next renders for T from *bundle*, with *slice_template* as the repository's slice.md."""
    prompts = tmp_path / "automation/prompts"
    prompts.mkdir(parents=True, exist_ok=True)
    (prompts / "base.md").write_text(shipped("base.md"), encoding="utf-8")
    (prompts / "slice.md").write_text(slice_template, encoding="utf-8")
    slice_record = policy.find_slice(policy.load_queue(repo / "automation/queue/slices.json"), "T")
    assert slice_record is not None
    return run_next.render_prompt(tmp_path, slice_record, bundle, repo / "automation/handoffs/next.json")


def test_the_prompt_shows_the_last_attempt_under_its_own_heading_before_the_previous_handoff(repo, tmp_path):
    put(repo, "20260101T120000Z-T.json", ATTEMPT)

    prompt = prompt_with(tmp_path, shipped("slice.md"), repo, bundle_of(repo))

    section = f"{run_next.PREVIOUS_ATTEMPT_HEADING}\n\n{ATTEMPT_SECTION['previous_attempt_summary']}\n\nPrevious handoff summary:"
    assert section in prompt
    assert "__PREVIOUS_ATTEMPT__" not in prompt
    # The heading claims no more than it knows: a later run may have ended without a handoff.
    assert "Below is the latest handoff it left; a later run may have ended without one." in prompt


def test_a_slice_without_a_handoff_of_its_own_gets_the_prompt_it_got_before(repo, tmp_path):
    bundle = bundle_of(repo)
    before = shipped("slice.md").replace("__PREVIOUS_ATTEMPT__\n", "")
    assert before != shipped("slice.md")

    assert prompt_with(tmp_path / "now", shipped("slice.md"), repo, bundle) == prompt_with(
        tmp_path / "before", before, repo, bundle
    )


def test_placeholder_tokens_in_handoff_text_reach_the_prompt_as_written(repo, tmp_path):
    # Handoff text is runner-written; a token in it is text, never a place for the supervisor to fill in.
    tokens = "__HANDOFF_PATH__ __CONTEXT_JSON__ __HANDOFF_TEMPLATE_JSON__"
    put(repo, "20260101T120000Z-T.json", legacy_handoff("T", status="failed", summary=f"Attempt {tokens}."))
    put(repo, "20260101T000000Z-P.json", legacy_handoff("P", summary=f"Predecessor {tokens}.", files_touched=["src/p.py"]))

    prompt = prompt_with(tmp_path, shipped("slice.md"), repo, bundle_of(repo))

    assert f"- Attempt {tokens}.\n" in prompt
    assert f"- Predecessor {tokens}.\n" in prompt
    assert prompt.count(str(repo / "automation/handoffs/next.json")) == 1


def test_a_kept_slice_template_without_the_placeholder_still_carries_the_attempt_in_the_context_json(repo, tmp_path):
    """A consumer keeps its own slice.md on sync (a template entry); the bundle still carries the attempt."""
    put(repo, "20260101T120000Z-T.json", ATTEMPT)

    prompt = prompt_with(tmp_path, shipped("slice.md").replace("__PREVIOUS_ATTEMPT__\n", ""), repo, bundle_of(repo))

    assert run_next.PREVIOUS_ATTEMPT_HEADING not in prompt
    assert '"previous_attempt": {' in prompt
    assert "make test failed: test_total expects 4, got 3." in prompt


# --- a delegated child lane ------------------------------------------------------------------------


def test_a_child_lane_does_not_inherit_its_parents_last_attempt():
    parent_bundle = {
        "queue": {"version": 1, "adjacent_queued_slices": []},
        "previous_handoff": None,
        "previous_attempt": {"slice_id": "P"},
        "previous_attempt_summary": "- The latest handoff this slice left, at `T0`, reported `failed`.",
        "documents": [],
    }

    bundle = lane_plan.child_bundle(parent_bundle, record("P.lexer", allowed_paths=["src/lexer/"]))

    assert "previous_attempt" not in bundle and "previous_attempt_summary" not in bundle
