"""A slice may say what done means, what to watch for and what is out of scope.

``acceptance_criteria``, ``edge_cases`` and ``non_goals`` are optional lists of plain sentences on a
slice record or a Kanban approval. They reach the runner in three places: the context bundle's
``slice`` section, the execution constraints, and the slice brief in the prompt. A slice without
them gets exactly the bundle and prompt it got before they existed, so benchmark lane B, which
renders the shipped prompt, is unchanged.

Before they existed a queue that used them failed to load, and ``run_next --dry-run`` printed a
Python traceback. An invalid queue now stops with the validation errors and a hint, as every other
configuration error does.
"""

from __future__ import annotations

import json
import subprocess
from pathlib import Path
from typing import Any

import pytest

from automation.context import build_context as bc
from automation.schemas.models import SliceQueue
from automation.supervisor import kanban_projection as kp
from automation.supervisor import policy, run_next
from automation.tests import test_run_next_single_slice
from automation.tests.test_build_context import queue as queue_of
from automation.tests.test_build_context import record
from automation.tests.test_kanban_projection import approval, board_of, by_id, overlay_with, sid, task
from automation.tests.test_run_next_single_slice import FIRST, SECOND, runs, statuses, supervise

consumer = test_run_next_single_slice.consumer
queue = test_run_next_single_slice.queue

REPO_ROOT = Path(__file__).resolve().parents[2]
FIELDS = ("acceptance_criteria", "edge_cases", "non_goals")
BRIEF = {
    "acceptance_criteria": ["`make check` passes", "The report names every refused path"],
    "edge_cases": ["An empty queue"],
    "non_goals": ["Changing the report's JSON shape"],
}


def bundle_for(slice_record: dict[str, Any]) -> dict[str, Any]:
    """The pieces of the bundle a slice's own fields decide."""
    return {"slice": bc.summarize_slice(slice_record), "execution_constraints": bc.build_execution_constraints(slice_record)}


def prompt_for(slice_record: dict[str, Any], tmp_path: Path) -> str:
    """The prompt for *slice_record*, with a context bundle built from it the way run_next builds one."""
    bundle = {
        **bundle_for(slice_record),
        "validation_ownership": bc.summarize_validation_ownership(slice_record),
        "policy_sentence": "policy",
        "queue": bc.build_queue_metadata(queue_of(slice_record), slice_record),
        "previous_handoff_summary": "None.",
        "documents": [],
        "handoff_template": bc.build_handoff_template(slice_record),
    }
    return run_next.render_prompt(REPO_ROOT, slice_record, bundle, tmp_path / "handoff.json")


class TestTheContract:
    def test_a_queue_with_the_fields_validates(self):
        policy.check_queue(queue_of(record("a", **BRIEF)))

    @pytest.mark.parametrize("field", FIELDS)
    @pytest.mark.parametrize(
        ("value", "error"),
        [
            ("one sentence", "Input should be a valid list"),
            ([""], "expected string length >= 1"),
            ([3], "Input should be a valid string"),
            (None, "Input should be a valid list"),
        ],
        ids=["a-string", "an-empty-item", "a-number", "null"],
    )
    def test_each_field_is_a_list_of_non_empty_strings(self, field, value, error):
        with pytest.raises(policy.InvalidQueue) as raised:
            policy.check_queue(queue_of(record("a", **{field: value})))

        assert f"$.slices[0].{field}" in str(raised.value)
        assert error in str(raised.value)

    @pytest.mark.parametrize("field", FIELDS)
    def test_the_generated_schema_offers_each_field_as_an_optional_list(self, field):
        schema = json.loads((REPO_ROOT / "automation/schemas/slice.schema.json").read_text(encoding="utf-8"))
        slice_schema = schema["$defs"]["SliceRecord"]

        assert slice_schema["properties"][field]["type"] == "array"
        assert slice_schema["properties"][field]["items"] == {"minLength": 1, "type": "string"}
        assert field not in slice_schema["required"]
        assert SliceQueue.model_json_schema()["$defs"]["SliceRecord"]["properties"][field] == slice_schema["properties"][field]


class TestTheContextBundle:
    def test_the_slice_section_carries_the_fields_that_are_set(self):
        summary = bc.summarize_slice(record("a", acceptance_criteria=["It works"], non_goals=["Speed"]))

        assert summary["acceptance_criteria"] == ["It works"]
        assert summary["non_goals"] == ["Speed"]
        assert "edge_cases" not in summary

    @pytest.mark.parametrize("value", [None, []], ids=["absent", "empty"])
    def test_a_slice_without_them_gets_the_bundle_it_always_got(self, value):
        plain = record("a")
        with_nothing = plain if value is None else record("a", **{field: value for field in FIELDS})

        assert bundle_for(with_nothing) == bundle_for(plain)
        assert set(bc.summarize_slice(plain)) == {
            "slice_id",
            "title",
            "status",
            "priority",
            "domain",
            "allowed_paths",
            "required_validations",
            "depends_on",
            "max_files_changed",
            "notes",
        }

    def test_each_field_adds_one_execution_constraint_before_the_handoff_line(self):
        plain = bc.build_execution_constraints(record("a"))
        constraints = bc.build_execution_constraints(record("a", **BRIEF))

        assert constraints == [
            *plain[:-1],
            "Meet every item in acceptance_criteria, and say in the handoff summary how each was met",
            "Handle every item in edge_cases, with a test where one fits",
            "Leave every item in non_goals out of this slice",
            plain[-1],
        ]

    def test_the_build_context_command_writes_them_into_the_bundle(self, tmp_path):
        repo = tmp_path / "repo"
        (repo / "automation/queue").mkdir(parents=True)
        (repo / "automation/handoffs").mkdir()
        (repo / "automation/queue/slices.json").write_text(json.dumps(queue_of(record("a", **BRIEF))), encoding="utf-8")
        subprocess.run(["git", "init", "-q", "-b", "main", str(repo)], check=True)
        git = ["git", "-C", str(repo), "-c", "user.name=t", "-c", "user.email=t@example.invalid", "-c", "commit.gpgsign=false"]
        subprocess.run([*git, "add", "-A"], check=True)
        subprocess.run([*git, "commit", "-q", "-m", "queue"], check=True)

        bundle = bc.build_context_bundle(
            repo_root=repo,
            queue_path=repo / "automation/queue/slices.json",
            handoff_dir=repo / "automation/handoffs",
            slice_id="a",
            max_doc_chars=100,
        )

        assert {field: bundle["slice"][field] for field in FIELDS} == BRIEF


class TestThePrompt:
    def test_the_slice_brief_lists_each_field_after_the_notes(self, tmp_path):
        prompt = prompt_for(record("a", **BRIEF), tmp_path)

        assert (
            "- `notes`: Notes a.\n"
            "- `acceptance_criteria`:\n"
            "- `make check` passes\n"
            "- The report names every refused path\n"
            "- `edge_cases`:\n"
            "- An empty queue\n"
            "- `non_goals`:\n"
            "- Changing the report's JSON shape\n"
            "\n"
            "Policy reminder:"
        ) in prompt

    def test_only_the_fields_that_are_set_are_listed(self, tmp_path):
        prompt = prompt_for(record("a", edge_cases=["An empty queue"]), tmp_path)

        assert "- `notes`: Notes a.\n- `edge_cases`:\n- An empty queue\n\nPolicy reminder:" in prompt
        assert "`acceptance_criteria`" not in prompt
        assert "`non_goals`" not in prompt

    @pytest.mark.parametrize("value", [None, []], ids=["absent", "empty"])
    def test_a_slice_without_them_gets_the_prompt_it_always_got(self, value, tmp_path):
        plain = record("a")
        with_nothing = plain if value is None else record("a", **{field: value for field in FIELDS})

        prompt = prompt_for(with_nothing, tmp_path)

        assert prompt == prompt_for(plain, tmp_path)
        assert "- `notes`: Notes a.\n\nPolicy reminder:" in prompt
        for field in FIELDS:
            assert field not in prompt

    def test_a_kept_slice_template_without_the_placeholder_still_renders(self, tmp_path):
        """A consumer keeps its own slice.md on sync (a template entry); the bundle still carries the fields."""
        prompts = tmp_path / "automation/prompts"
        prompts.mkdir(parents=True)
        (prompts / "base.md").write_text((REPO_ROOT / "automation/prompts/base.md").read_text(encoding="utf-8"))
        shipped = (REPO_ROOT / "automation/prompts/slice.md").read_text(encoding="utf-8")
        (prompts / "slice.md").write_text(shipped.replace("__SLICE_BRIEF__\n", ""), encoding="utf-8")
        slice_record = record("a", **BRIEF)
        bundle = {
            **bundle_for(slice_record),
            "validation_ownership": [],
            "policy_sentence": "policy",
            "queue": bc.build_queue_metadata(queue_of(slice_record), slice_record),
            "previous_handoff_summary": "None.",
            "documents": [],
            "handoff_template": bc.build_handoff_template(slice_record),
        }

        prompt = run_next.render_prompt(tmp_path, slice_record, bundle, tmp_path / "handoff.json")

        assert "- `acceptance_criteria`:" not in prompt
        assert '"acceptance_criteria": [' in prompt  # the context JSON
        assert "- Meet every item in acceptance_criteria" in prompt  # the execution constraints


class TestKanbanApprovals:
    def test_an_approval_carries_the_fields_into_its_projected_slice(self):
        overlay = overlay_with(approved={"t_000000b1": approval(**BRIEF), "t_000000b2": approval()})

        slices = by_id(kp.project(board_of(task("t_000000b1"), task("t_000000b2")), overlay))

        assert {field: slices[sid("t_000000b1")][field] for field in FIELDS} == BRIEF
        assert not set(FIELDS) & set(slices[sid("t_000000b2")])


class TestAnInvalidQueue:
    def test_it_is_still_a_value_error_for_callers_that_catch_one(self):
        assert issubclass(policy.InvalidQueue, ValueError)
        assert issubclass(policy.InvalidQueue, policy.ConfigError)

    def test_an_unknown_field_names_where_the_fields_are_listed(self):
        with pytest.raises(policy.InvalidQueue) as raised:
            policy.check_queue(queue_of(record("a", acceptance_critera=["typo"])))

        assert str(raised.value) == (
            "Invalid queue file:\n"
            "- $.slices[0].acceptance_critera: additional property not allowed\n"
            f"{policy.UNKNOWN_QUEUE_FIELD_HINT}"
        )

    def test_other_schema_errors_get_no_unknown_field_hint(self):
        with pytest.raises(policy.InvalidQueue) as raised:
            policy.check_queue(queue_of(record("a", priority=-1)))

        assert policy.UNKNOWN_QUEUE_FIELD_HINT not in str(raised.value)

    def test_an_integrity_failure_is_one_too(self):
        with pytest.raises(policy.InvalidQueue, match="^Queue integrity failure:"):
            policy.check_queue(queue_of(record("a", depends_on=["ghost"])))

    @pytest.mark.parametrize("flag", ["--dry-run", "--single-slice"])
    def test_run_next_stops_without_a_traceback_and_claims_nothing(self, queue, monkeypatch, capsys, flag):
        path, log = queue
        data = json.loads(path.read_text(encoding="utf-8"))
        data["slices"][0]["acceptance_critera"] = ["typo"]
        path.write_text(json.dumps(data, indent=2) + "\n", encoding="utf-8")

        assert supervise(monkeypatch, flag) == 2

        captured = capsys.readouterr()
        assert captured.out == ""
        assert captured.err == (
            "stop: Invalid queue file:\n"
            "- $.slices[0].acceptance_critera: additional property not allowed\n"
            f"{policy.UNKNOWN_QUEUE_FIELD_HINT}\n"
        )
        assert runs(log) == []
        assert statuses(path) == {FIRST: "queued", SECOND: "queued"}

    def test_a_queue_using_the_fields_runs(self, queue, monkeypatch, capsys):
        path, log = queue
        data = json.loads(path.read_text(encoding="utf-8"))
        data["slices"][0].update(BRIEF)
        path.write_text(json.dumps(data, indent=2) + "\n", encoding="utf-8")
        git = ["git", "-C", str(path.parents[2]), "-c", "user.name=t", "-c", "user.email=t@example.invalid"]
        subprocess.run([*git, "commit", "-q", "-am", "brief"], check=True)

        assert supervise(monkeypatch, "--single-slice") == 0

        assert runs(log) == [FIRST]
        assert statuses(path)[FIRST] == "done"
