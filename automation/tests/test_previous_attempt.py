"""A slice that is run again sees how its own last attempt ended.

When a slice fails, blocks or is rejected and a person queues it again, its handoff from that attempt
is still in the handoff directory. The context bundle used to look only at the handoffs of the
slice's dependencies and of earlier slices, so the new run could not see why the last one ended
as it did, and tended to repeat it. The bundle now carries the slice's own latest handoff in a
section of its own, ``previous_attempt``, beside the predecessor's ``previous_handoff``, and the
prompt shows it under its own heading.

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
        "- This slice's last attempt ended with `failed` at `2026-01-01T12:00:00Z`.\n"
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


def bundle_of(repo: Path) -> dict[str, Any]:
    return bc.build_context_bundle(
        repo_root=repo,
        queue_path=repo / "automation/queue/slices.json",
        handoff_dir=handoff_dir(repo),
        slice_id="T",
        now=lambda: NOW,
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


def test_a_slice_without_a_handoff_of_its_own_gets_the_prompt_it_got_before(repo, tmp_path):
    bundle = bundle_of(repo)
    before = shipped("slice.md").replace("__PREVIOUS_ATTEMPT__\n", "")
    assert before != shipped("slice.md")

    assert prompt_with(tmp_path / "now", shipped("slice.md"), repo, bundle) == prompt_with(
        tmp_path / "before", before, repo, bundle
    )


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
        "previous_attempt_summary": "- This slice's last attempt ended with `failed` at `T0`.",
        "documents": [],
    }

    bundle = lane_plan.child_bundle(parent_bundle, record("P.lexer", allowed_paths=["src/lexer/"]))

    assert "previous_attempt" not in bundle and "previous_attempt_summary" not in bundle
