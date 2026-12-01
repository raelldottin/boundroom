"""The vocabulary matches the code, both ways, and the pages built from it match the vocabulary (RA-ONT-001).

``automation/vocabulary/terms.json`` is the single source of Boundroom's terms. These tests fail
when the code can emit or accept a status, proof level, decision, reason code or exit code the
vocabulary doesn't define, when the vocabulary defines one nothing emits or accepts, when a
concept's exit code or queue status disagrees with the code, and when a generated page was edited
by hand.

Where the code declares its values, they are read from the declaration: the ``Literal`` types and
Pydantic models in ``automation/schemas/models.py`` and ``handoff_summary.py``, ``lane_admission``'s
``HoldReason``, the metric catalogue in ``telemetry_metrics`` and ``operator_status.INCOMPLETE``.
Reason codes are string literals scattered through the supervisor, so they are collected from its
source with ``ast``, deterministically, from the calls that emit them: ``fail()`` and
``Failure()``, a ``code=`` or ``reason_code=`` keyword, ``session_error()``'s branches,
``_refusal()``, ``ConfigError()`` messages that start with a code, ``tracer.fail()`` and the
metric calls. Each collector takes source text, so the planted-bug tests below feed it some.
"""

from __future__ import annotations

import ast
import contextlib
import copy
import functools
import io
import json
import re
import tempfile
import unittest
from pathlib import Path
from typing import Any, Mapping, Optional, get_args

from automation.schemas import models
from automation.supervisor import handoff_summary, lane_admission, lane_telemetry, operator_status, policy, telemetry_metrics
from automation.tests import test_operator_docs as operator_docs
from automation.vocabulary import generate

REPO_ROOT = Path(__file__).resolve().parents[2]
SUPERVISOR = REPO_ROOT / "automation/supervisor"
CODE_DIRS = (REPO_ROOT / "automation/supervisor", REPO_ROOT / "automation/context")
RUN_NEXT = "run_next"
LANE_MODULES = ("run_lanes", "lane_plan", "lane_recovery")
REASON_CODE = re.compile(r"^([a-z]+(?:_[a-z0-9]+)+): ")
AGENT = generate.AGENT_EXIT
VOCABULARY = generate.load()


def source(module: str) -> str:
    return (SUPERVISOR / f"{module}.py").read_text(encoding="utf-8")


@functools.cache
def code_sources() -> dict[str, str]:
    """Every module of the supervisor and the context builder, by name."""
    return {path.stem: path.read_text(encoding="utf-8") for directory in CODE_DIRS for path in sorted(directory.glob("*.py"))}


# --- Collectors -----------------------------------------------------------------------------


def _constants(tree: ast.Module) -> dict[str, Any]:
    """A module's top-level ``NAME = <literal>`` assignments."""
    found: dict[str, Any] = {}
    for node in tree.body:
        if isinstance(node, ast.Assign) and isinstance(node.value, ast.Constant):
            for target in node.targets:
                if isinstance(target, ast.Name):
                    found[target.id] = node.value.value
    return found


def _resolve(node: ast.AST, own: Mapping[str, Any], others: Mapping[str, Mapping[str, Any]]) -> Any:
    """The literal *node* is, directly, through a module constant, or through another module's (``lane_plan.X``)."""
    if isinstance(node, ast.Constant):
        return node.value
    if isinstance(node, ast.Name):
        return own.get(node.id)
    if isinstance(node, ast.Attribute) and isinstance(node.value, ast.Name):
        return others.get(node.value.id, {}).get(node.attr)
    return None


def _strings(node: ast.AST, own: Mapping[str, Any], others: Mapping[str, Mapping[str, Any]]) -> list[str]:
    """The non-empty strings an expression can be: a literal, a constant, or ``x or "literal"``."""
    values = node.values if isinstance(node, ast.BoolOp) else [node]
    found = [_resolve(value, own, others) for value in values]
    return [value for value in found if isinstance(value, str) and value]


def _called(node: ast.Call) -> tuple[Optional[str], str]:
    """The module a call names (``run_next`` in ``run_next.fail``) and the function's name."""
    func = node.func
    if isinstance(func, ast.Name):
        return None, func.id
    if isinstance(func, ast.Attribute):
        return (func.value.id if isinstance(func.value, ast.Name) else ast.unparse(func.value)), func.attr
    return None, ""


def reason_codes(sources: Mapping[str, str]) -> dict[str, dict[str, set[Any]]]:
    """Each slice reason code the modules emit, to the modules that emit it and the exit codes it goes with.

    An exit code is None where the source doesn't show one, and ``agent`` where it is the agent's own.
    """
    trees = {name: ast.parse(text) for name, text in sources.items()}
    constants = {name: _constants(tree) for name, tree in trees.items()}
    found: dict[str, dict[str, set[Any]]] = {}

    def add(code: str, module: str, exit_code: Any) -> None:
        found.setdefault(code, {}).setdefault(module, set()).add(exit_code)

    for module, tree in trees.items():
        own = constants[module]
        for node in ast.walk(tree):
            if isinstance(node, ast.FunctionDef) and node.name == "session_error":
                # "agent_timeout" if exit_code == 124 else "agent_exit_nonzero"
                for branch in ast.walk(node):
                    if isinstance(branch, ast.IfExp) and isinstance(branch.test, ast.Compare):
                        timeout = _resolve(branch.test.comparators[0], own, constants)
                        for code in _strings(branch.body, own, constants):
                            add(code, module, timeout)
                        for code in _strings(branch.orelse, own, constants):
                            add(code, module, AGENT)
            if not isinstance(node, ast.Call):
                continue
            owner, name = _called(node)
            if name in ("fail", "Failure") and owner in (None, RUN_NEXT) and len(node.args) >= 2:
                exit_code = _resolve(node.args[2], own, constants) if len(node.args) > 2 else (2 if name == "fail" else None)
                for code in _strings(node.args[1], own, constants):
                    add(code, module, exit_code)
            for keyword in node.keywords:
                if keyword.arg in ("code", "reason_code"):
                    for code in _strings(keyword.value, own, constants):
                        add(code, module, None)
    return found


def reason_queue_statuses(sources: Mapping[str, str]) -> dict[str, set[str]]:
    """Each reason code to the literal queue statuses written beside it in one call:
    ``replace(item, queue_status="queued", reason_code=RECOVERED)``."""
    found: dict[str, set[str]] = {}
    trees = {name: ast.parse(text) for name, text in sources.items()}
    constants = {name: _constants(tree) for name, tree in trees.items()}
    for module, tree in trees.items():
        for node in ast.walk(tree):
            if isinstance(node, ast.Call):
                keywords = {k.arg: k.value for k in node.keywords}
                status = keywords.get("queue_status")
                for key in ("code", "reason_code"):
                    if key in keywords and isinstance(status, ast.Constant):
                        for code in _strings(keywords[key], constants[module], constants):
                            found.setdefault(code, set()).add(str(status.value))
    return found


def done_exit_codes(text: str) -> dict[bool, int]:
    """The exit code for a ``done`` queue status and for any other: ``0 if report.queue_status == "done" else 1``."""
    for node in ast.walk(ast.parse(text)):
        if (
            isinstance(node, ast.IfExp)
            and isinstance(node.test, ast.Compare)
            and isinstance(node.test.left, ast.Attribute)
            and node.test.left.attr == "queue_status"
            and isinstance(node.test.comparators[0], ast.Constant)
            and node.test.comparators[0].value == "done"
            and isinstance(node.body, ast.Constant)
            and isinstance(node.body.value, int)
            and isinstance(node.orelse, ast.Constant)
            and isinstance(node.orelse.value, int)
        ):
            return {True: node.body.value, False: node.orelse.value}
    return {}


def config_error_codes(sources: Mapping[str, str]) -> set[str]:
    """The codes that open a ``ConfigError`` message: ``ConfigError(f"runner_rules_symlink: ...")``."""
    found: set[str] = set()
    for text in sources.values():
        for node in ast.walk(ast.parse(text)):
            if isinstance(node, ast.Call) and _called(node)[1] == "ConfigError" and node.args:
                first = node.args[0]
                while isinstance(first, ast.BinOp):
                    first = first.left
                if isinstance(first, ast.JoinedStr) and first.values:
                    first = first.values[0]
                if isinstance(first, ast.Constant) and isinstance(first.value, str) and (match := REASON_CODE.match(first.value)):
                    found.add(match.group(1))
    return found


def first_string_arguments(text: str, function: str) -> set[str]:
    """The literal first argument of every call to *function*."""
    return {
        node.args[0].value
        for node in ast.walk(ast.parse(text))
        if isinstance(node, ast.Call)
        and _called(node)[1] == function
        and node.args
        and isinstance(node.args[0], ast.Constant)
        and isinstance(node.args[0].value, str)
    }


def span_error_codes(sources: Mapping[str, str]) -> set[str]:
    """The literal codes a span is failed with: ``tracer.fail(span, "exit_nonzero")``, never ``run_next.fail``."""
    found: set[str] = set()
    for text in sources.values():
        for node in ast.walk(ast.parse(text)):
            if isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute) and node.func.attr == "fail":
                owner = _called(node)[0]
                if owner != RUN_NEXT and len(node.args) == 2 and isinstance(node.args[1], ast.Constant):
                    found.add(str(node.args[1].value))
    return found


def metric_labels(text: str, metric: str, label: str) -> set[str]:
    """The literal values a module gives *label* when it records *metric*."""
    found: set[str] = set()
    for node in ast.walk(ast.parse(text)):
        if isinstance(node, ast.Call) and _called(node)[1] == "metric" and node.args:
            if isinstance(node.args[0], ast.Constant) and node.args[0].value == metric:
                for keyword in node.keywords:
                    if keyword.arg == label and isinstance(keyword.value, ast.Constant):
                        found.add(str(keyword.value.value))
    return found


def _literals(node: ast.AST) -> Optional[set[str]]:
    """The strings an expression can be when each is written as a literal: ``"a"``, or ``"a" if x else "b"``."""
    if isinstance(node, ast.Constant) and isinstance(node.value, str):
        return {node.value}
    if isinstance(node, ast.IfExp):
        body, orelse = _literals(node.body), _literals(node.orelse)
        return None if body is None or orelse is None else body | orelse
    return None


def _parameter_literals(tree: ast.Module, function: ast.FunctionDef, name: str) -> Optional[set[str]]:
    """Every literal parameter *name* of *function* can hold: its default, and what each call in the module passes it.

    None when a value isn't a literal, or a call could pass it by position, so the caller can't miss one.
    """
    args = function.args
    positional = [arg.arg for arg in (*args.posonlyargs, *args.args)]
    defaults = dict(zip(positional[len(positional) - len(args.defaults) :], args.defaults))
    defaults |= {arg.arg: default for arg, default in zip(args.kwonlyargs, args.kw_defaults) if default is not None}
    if name not in positional and name not in {arg.arg for arg in args.kwonlyargs}:
        return None
    found: set[str] = set()
    values = [defaults[name]] if name in defaults else []
    for node in ast.walk(tree):
        if isinstance(node, ast.Call) and _called(node)[1] == function.name:
            if name in positional and len(node.args) > positional.index(name):
                return None
            values += [keyword.value for keyword in node.keywords if keyword.arg == name]
    for value in values:
        literals = _literals(value)
        if literals is None:
            return None
        found |= literals
    return found


def keyword_pairs(text: str, function: str) -> set[tuple[str, str]]:
    """The ``(decision, queue_status)`` pairs of every call to *function* whose decision is a literal.

    The queue status is a literal, a literal choice, or a parameter of the function the call is in, whose
    values are read from its default and its callers (``_fail(..., queue_status="blocked" if ... else "failed")``).
    A status this can't resolve raises, so a pair is never dropped silently.
    """
    tree = ast.parse(text)
    enclosing: dict[ast.AST, ast.FunctionDef] = {}
    for scope in ast.walk(tree):
        if isinstance(scope, ast.FunctionDef):
            for inner in ast.walk(scope):
                enclosing[inner] = scope  # walked outer first, so the innermost function wins
    found: set[tuple[str, str]] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Call) and _called(node)[1] == function:
            keywords = {k.arg: k.value for k in node.keywords}
            decision, status = keywords.get("decision"), keywords.get("queue_status")
            if not (isinstance(decision, ast.Constant) and isinstance(decision.value, str)) or status is None:
                continue
            statuses = _literals(status)
            if statuses is None and isinstance(status, ast.Name) and node in enclosing:
                statuses = _parameter_literals(tree, enclosing[node], status.id)
            if statuses is None:
                raise ValueError(f"line {node.lineno}: can't resolve the queue status of {function}({decision.value!r})")
            found |= {(decision.value, queue_status) for queue_status in statuses}
    return found


def statuses_by_decision(pairs: set[tuple[str, str]]) -> dict[str, set[str]]:
    found: dict[str, set[str]] = {}
    for decision, status in pairs:
        found.setdefault(decision, set()).add(status)
    return found


def command_exit_codes() -> set[int]:
    """Every exit code a documented command's source can exit with, by test_operator_docs' extraction."""
    found: set[int] = set()
    for command in operator_docs.commands():
        found |= operator_docs.exit_codes(command) | operator_docs.PASSED_THROUGH.get(command, set())
    return found


def codes(family: str, vocabulary: Mapping[str, Any] = VOCABULARY) -> set[str]:
    return set(generate.codes(vocabulary, family))


def by_code(family: str, vocabulary: Mapping[str, Any] = VOCABULARY) -> dict[str, dict[str, Any]]:
    return {concept["notation"]: concept for concept in generate.members(vocabulary, family)}


def literal(annotation: Any) -> set[str]:
    return set(get_args(annotation))


@functools.cache
def slice_reason_codes() -> dict[str, dict[str, set[Any]]]:
    return reason_codes({name: source(name) for name in (RUN_NEXT, *LANE_MODULES)})


class DriftAssertions(unittest.TestCase):
    def assert_same(self, emitted: set[Any], family: str) -> None:
        """*emitted*, the values the code emits or accepts, are exactly *family*'s codes."""
        defined, emitted = codes(family), set(map(str, emitted))
        undefined, unused = sorted(emitted - defined), sorted(defined - emitted)
        self.assertFalse(undefined, f"the code emits or accepts {undefined}, which terms.json's {family!r} doesn't define")
        self.assertFalse(unused, f"terms.json's {family!r} defines {unused}, which nothing emits or accepts")


# --- The code against the vocabulary --------------------------------------------------------


class StatusAndProofTests(DriftAssertions):
    def test_slice_statuses_are_the_queue_schemas(self) -> None:
        self.assert_same(literal(models.SliceStatus), "slice-status")
        self.assert_same(set(telemetry_metrics.QUEUE_STATUSES), "slice-status")

    def test_handoff_values_are_the_handoff_schemas(self) -> None:
        self.assert_same(literal(models.HandoffStatus), "handoff-status")
        self.assert_same(literal(models.RepoCleanStatus), "repo-clean-status")
        self.assert_same(literal(models.GitMirrorStatus), "git-mirror-status")

    def test_proof_levels_are_the_schemas_in_the_ladders_order(self) -> None:
        ladder = generate.codes(VOCABULARY, "proof-level")
        self.assertEqual(list(get_args(models.ProofLevel)), ladder)
        self.assertEqual(sorted(policy.PROOF_LADDER, key=policy.PROOF_LADDER.__getitem__), ladder)


class DecisionTests(DriftAssertions):
    def test_decisions_are_the_ones_policy_returns_with_their_queue_statuses(self) -> None:
        pairs = keyword_pairs(source("policy"), "CompletionDecision")
        self.assert_same({decision for decision, _ in pairs}, "decision")
        self.assert_same(literal(handoff_summary.DecisionReport.model_fields["decision"].annotation), "decision")
        defined = by_code("decision")
        for decision, statuses in statuses_by_decision(pairs).items():
            with self.subTest(decision=decision):
                self.assertEqual(set(generate.queue_statuses(defined[decision])), statuses)

    def test_evaluation_decisions_are_the_ones_evaluate_handoff_reports(self) -> None:
        pairs = keyword_pairs(source("evaluate_handoff"), "EvaluationReport")
        self.assert_same({decision for decision, _ in pairs}, "evaluation-decision")
        self.assert_same(set(handoff_summary.EVALUATION_DECISIONS), "evaluation-decision")
        self.assert_same(literal(handoff_summary.EvaluationReport.model_fields["decision"].annotation), "evaluation-decision")
        defined = by_code("evaluation-decision")
        for decision, statuses in statuses_by_decision(pairs).items():
            with self.subTest(decision=decision):
                self.assertEqual(set(generate.queue_statuses(defined[decision])), statuses)

    def test_evaluation_decisions_exit_codes_are_the_ones_evaluate_handoff_exits_with(self) -> None:
        exits = done_exit_codes(source("evaluate_handoff"))
        self.assertEqual(set(exits), {True, False})
        for code, concept in by_code("evaluation-decision").items():
            with self.subTest(decision=code):
                for status in generate.queue_statuses(concept):
                    self.assertEqual(concept["exitCode"], exits[status == "done"])

    def test_the_decision_metric_adds_only_the_metric_decisions(self) -> None:
        reported = codes("decision") | codes("evaluation-decision")
        self.assert_same(set(telemetry_metrics.DECISIONS) - reported, "metric-decision")
        self.assertTrue(reported <= set(telemetry_metrics.DECISIONS))
        pairs = keyword_pairs(source(RUN_NEXT), "metric")
        self.assert_same({decision for decision, _ in pairs}, "metric-decision")
        defined = by_code("metric-decision")
        for decision, statuses in statuses_by_decision(pairs).items():
            with self.subTest(decision=decision):
                self.assertEqual(set(generate.queue_statuses(defined[decision])), statuses)


class ReasonCodeTests(DriftAssertions):
    def test_failure_reasons_are_the_ones_run_next_emits(self) -> None:
        self.assert_same({code for code, where in slice_reason_codes().items() if RUN_NEXT in where}, "failure-reason")

    def test_lane_failure_reasons_are_the_ones_only_a_lane_emits(self) -> None:
        lanes_only = {code for code, where in slice_reason_codes().items() if RUN_NEXT not in where}
        recovery = {code for code in lanes_only if set(slice_reason_codes()[code]) == {"lane_recovery"}}
        self.assert_same(lanes_only - recovery, "lane-failure-reason")
        self.assert_same(recovery, "recovery-reason")

    def test_each_reason_codes_exit_code_is_the_one_the_code_exits_with(self) -> None:
        defined = {**by_code("failure-reason"), **by_code("lane-failure-reason"), **by_code("recovery-reason")}
        for code, where in slice_reason_codes().items():
            exits = set().union(*where.values()) - {None}
            with self.subTest(code=code):
                self.assertEqual(exits, {defined[code]["exitCode"]} if "exitCode" in defined[code] else set())

    def test_each_reason_codes_queue_status_is_the_one_written_with_it(self) -> None:
        written = reason_queue_statuses({name: source(name) for name in (RUN_NEXT, *LANE_MODULES)})
        for family in ("failure-reason", "lane-failure-reason", "recovery-reason"):
            for code, concept in by_code(family).items():
                with self.subTest(code=code):
                    # Most reason codes reach the queue through a failure report, not beside a literal status,
                    # so a status written with one must be the concept's, and nothing more is required.
                    expected = set(generate.queue_statuses(concept))
                    self.assertLessEqual(written.get(code, set()), expected)
        self.assertEqual(written.get("lane_recovered"), {"queued"})  # the extraction sees what it should

    def test_only_exit_codes_a_test_checks_against_the_code_are_recorded(self) -> None:
        # Each family below has its exit codes compared with the code by a test in this file. An exit code in
        # any other family would be a claim nothing checks.
        checked = {"failure-reason", "lane-failure-reason", "refusal-code", "evaluation-decision", "exit-code"}
        claimed = {generate.family_of(c["id"]) for c in VOCABULARY["concepts"] if "exitCode" in c}
        self.assertEqual(claimed - checked, set())

    def test_prompt_errors_are_the_codes_config_errors_open_with(self) -> None:
        self.assert_same(config_error_codes(code_sources()), "prompt-error")

    def test_refusal_codes_are_operator_status_refusals_with_their_exit_codes(self) -> None:
        self.assert_same(first_string_arguments(source("operator_status"), "_refusal"), "refusal-code")
        for code, concept in by_code("refusal-code").items():
            with self.subTest(code=code):
                expected = operator_status.EX_INCOMPLETE if code in operator_status.INCOMPLETE else None
                self.assertEqual(concept.get("exitCode"), expected)

    def test_admission_results_are_the_hold_reasons_and_admitted(self) -> None:
        admitted = metric_labels(source("run_lanes"), "boundroom.lanes.admission", "result")
        self.assert_same(literal(lane_admission.HoldReason) | admitted, "admission-result")
        self.assert_same(set(telemetry_metrics.ADMISSION_RESULTS), "admission-result")

    def test_span_error_codes_are_the_ones_spans_are_failed_with(self) -> None:
        _, sync_programs = operator_docs.shell_parts("Tools/boundroom-sync.sh")
        sources = {**code_sources(), **{f"sync-{i}": program for i, program in enumerate(sync_programs)}}
        # A lane span's interrupt is the one error status not passed to tracer.fail().
        self.assert_same(span_error_codes(sources) | {lane_telemetry.INTERRUPTED}, "span-status")


class ExitCodeTests(DriftAssertions):
    def test_exit_codes_are_the_ones_commands_exit_with_or_pass_through(self) -> None:
        passed_through = {
            exit_code for where in slice_reason_codes().values() for exits in where.values() for exit_code in exits
        } - {None, AGENT}
        self.assert_same(command_exit_codes() | passed_through, "exit-code")

    def test_every_documented_exit_code_is_defined(self) -> None:
        documented = {int(code) for code in operator_docs.TABLE_CODE.findall(operator_docs.REFERENCE.read_text(encoding="utf-8"))}
        self.assertEqual(documented - {int(code) for code in codes("exit-code")}, set())


# --- The pages against the vocabulary -------------------------------------------------------


def _slug(heading: str) -> str:
    """Python-Markdown's anchor for a heading (``markdown.extensions.toc.slugify``)."""
    return re.sub(r"[-\s]+", "-", re.sub(r"[^\w\s-]", "", heading).strip().lower())


def headings(text: str) -> list[str]:
    """A Markdown page's headings, leaving out ``#`` lines inside fenced code."""
    found, fenced = [], False
    for line in text.splitlines():
        if line.lstrip().startswith(("```", "~~~")):
            fenced = not fenced
        elif not fenced and (match := re.match(r"^#{1,6} (.+)$", line)):
            found.append(match.group(1))
    return found


def between(text: str, start: str, end: str) -> str:
    """The text after *start* up to *end*, or a failure naming what the page no longer says."""
    if start not in text:
        raise AssertionError(f"automation/README.md no longer says {start!r}; update this test with it")
    return text.split(start, 1)[1].split(end, 1)[0]


class PageTests(unittest.TestCase):
    def test_the_vocabulary_is_well_formed(self) -> None:
        self.assertEqual(generate.problems(VOCABULARY), [])

    def test_the_generated_pages_match_the_vocabulary(self) -> None:
        self.assertEqual(generate.stale(VOCABULARY), [], generate.RUN_HINT)

    def test_every_owner_is_a_page_and_heading_that_exists(self) -> None:
        for concept in VOCABULARY["concepts"]:
            if "owner" not in concept:
                continue
            path, _, anchor = concept["owner"].partition("#")
            with self.subTest(concept=concept["id"]):
                self.assertTrue((REPO_ROOT / path).is_file(), f"{path} doesn't exist")
                if anchor:
                    found = headings((REPO_ROOT / path).read_text(encoding="utf-8"))
                    self.assertIn(anchor, {_slug(heading) for heading in found})

    def test_the_harness_guides_hand_written_lists_name_the_vocabularys_codes(self) -> None:
        guide = (REPO_ROOT / "automation/README.md").read_text(encoding="utf-8")
        status_line = between(guide, "- `status`: one of ", "\n")
        decisions = between(guide, "Decision values:\n\n", "\n\n")
        clean = between(guide, "records whether the repository was ", "\n")
        mirror = between(guide, "records whether the branch was ", "\n")
        self.assertEqual(set(re.findall(r"`([a-z_]+)`", status_line)), codes("slice-status"))
        self.assertEqual(set(re.findall(r"^- `([a-z_]+)`:", decisions, re.MULTILINE)), codes("decision"))
        self.assertEqual(set(re.findall(r"`([a-z-]+)`", clean)), codes("repo-clean-status"))
        self.assertEqual(set(re.findall(r"`([a-z-]+)`", mirror)), codes("git-mirror-status"))

    def test_every_generated_page_exists_here(self) -> None:
        # The generator leaves out a page a repository doesn't have, as a consumer lacks docs/reference/.
        for page in (*generate.PAGES, generate.GLOSSARY, generate.LADDER):
            with self.subTest(page=page):
                self.assertTrue((REPO_ROOT / page).is_file())

    def test_the_glossary_is_in_the_site_navigation(self) -> None:
        self.assertIn(f"reference/{Path(generate.GLOSSARY).name}", (REPO_ROOT / "mkdocs.yml").read_text(encoding="utf-8"))

    def test_the_vocabulary_ships_to_consumers(self) -> None:
        manifest = json.loads((REPO_ROOT / "automation/reusable-manifest.json").read_text(encoding="utf-8"))
        shipped = {entry["destination"] for entry in manifest["entries"] if entry.get("component") is None}
        self.assertIn("automation/vocabulary", shipped)
        # A consumer's harness guide is built from the vocabulary, so the vocabulary must go with it.
        self.assertTrue({page for page in generate.PAGES if page.startswith("automation/")} <= shipped)


# --- The guards themselves, against planted bugs --------------------------------------------


def planted(change: Any) -> dict[str, Any]:
    vocabulary = copy.deepcopy(VOCABULARY)
    change(vocabulary)
    return vocabulary


def drop(vocabulary: dict[str, Any], concept_id: str) -> None:
    vocabulary["concepts"] = [concept for concept in vocabulary["concepts"] if concept["id"] != concept_id]


def concept(vocabulary: dict[str, Any], concept_id: str) -> dict[str, Any]:
    return generate.concepts_by_id(vocabulary)[concept_id]


class CollectorTests(unittest.TestCase):
    def test_a_reason_code_added_in_code_only_is_collected_with_its_exit_code(self) -> None:
        found = reason_codes(
            {
                "run_next": 'def f():\n    return fail("Bad.", "planted_reason")\n',
                "run_lanes": 'REFUSED = 2\nx = run_next.Failure("Bad.", "planted_lane_reason", REFUSED)\n',
                "lane_plan": 'CODE = "planted_constant"\nx = run_next.Failure("Bad.", CODE, 7)\ny = tracer.fail(span, "not_a_reason")\n',
                "lane_recovery": 'x = replace(item, reason_code="")\ny = ParentFailure(code=verdict.code or "planted_default")\n',
            }
        )
        self.assertEqual(
            found,
            {
                "planted_reason": {"run_next": {2}},
                "planted_lane_reason": {"run_lanes": {2}},
                "planted_constant": {"lane_plan": {7}},
                "planted_default": {"lane_recovery": {None}},
            },
        )

    def test_session_errors_branches_give_their_exit_codes(self) -> None:
        text = 'def session_error(exit_code):\n    return "slow" if exit_code == 124 else "nonzero"\n'
        self.assertEqual(reason_codes({"run_next": text}), {"slow": {"run_next": {124}}, "nonzero": {"run_next": {AGENT}}})

    def test_only_messages_that_open_with_a_code_are_prompt_errors(self) -> None:
        text = (
            'raise policy.ConfigError(f"planted_code: {path} is wrong")\n'
            'raise ConfigError("other_code: " + ", ".join(x))\n'
            'raise ConfigError(f"missing file: {path}")\n'
            'raise ConfigError("--report-file must be outside the repository")\n'
        )
        self.assertEqual(config_error_codes({"m": text}), {"planted_code", "other_code"})

    def test_span_codes_skip_run_next_fail(self) -> None:
        text = 'tracer.fail(root, "exit_nonzero")\nrun_next.fail("Bad.", "git_error")\nfail("Bad.", "x")\n'
        self.assertEqual(span_error_codes({"m": text}), {"exit_nonzero"})

    def test_a_queue_status_parameter_is_read_from_its_default_and_its_callers(self) -> None:
        text = (
            "def _fail(f, *, queue_status='failed'):\n"
            "    return Report(decision='reject', queue_status=queue_status)\n"
            "def decide(f):\n"
            "    if f.x:\n"
            "        return _fail(f, queue_status='blocked' if f.y else 'failed')\n"
            "    return Report(decision='accept', queue_status='done')\n"
        )
        self.assertEqual(keyword_pairs(text, "Report"), {("reject", "failed"), ("reject", "blocked"), ("accept", "done")})

    def test_a_queue_status_it_cant_resolve_raises(self) -> None:
        computed = "def _fail(f, queue_status):\n    return Report(decision='reject', queue_status=queue_status)\n"
        with self.assertRaisesRegex(ValueError, "can't resolve the queue status of Report\\('reject'\\)"):
            keyword_pairs(computed + "_fail(f, status_of(f))\n", "Report")
        with self.assertRaisesRegex(ValueError, "can't resolve"):
            keyword_pairs("Report(decision='reject', queue_status=f.status)\n", "Report")

    def test_metric_labels_read_only_the_named_metric(self) -> None:
        text = 'tracer.metric("a.metric", result="admitted")\ntracer.metric("other", result="no")\ntracer.metric("a.metric", result=x)\n'
        self.assertEqual(metric_labels(text, "a.metric", "result"), {"admitted"})


class DriftGuardTests(DriftAssertions):
    def test_a_code_missing_from_the_vocabulary_fails_the_drift_check(self) -> None:
        with self.assertRaisesRegex(
            AssertionError, r"emits or accepts \['planted'\], which terms.json's 'slice-status' doesn't define"
        ):
            self.assert_same(codes("slice-status") | {"planted"}, "slice-status")

    def test_a_code_nothing_emits_fails_the_drift_check(self) -> None:
        with self.assertRaisesRegex(AssertionError, r"defines \['queued'\], which nothing emits"):
            self.assert_same(codes("slice-status") - {"queued"}, "slice-status")


class ValidationTests(unittest.TestCase):
    def test_a_member_without_its_family_is_refused(self) -> None:
        vocabulary = planted(lambda v: concept(v, "decision/stop").update(broader=["verdict"]))
        self.assertIn("decision/stop: broader must name its family 'decision'", generate.problems(vocabulary))

    def test_a_notation_that_isnt_the_code_is_refused(self) -> None:
        vocabulary = planted(lambda v: concept(v, "slice-status/done").update(notation="Done"))
        self.assertIn("slice-status/done: notation must be the code after the '/', exactly", generate.problems(vocabulary))

    def test_an_exit_code_without_a_concept_is_refused(self) -> None:
        vocabulary = planted(lambda v: concept(v, "failure-reason/git_error").update(exitCode=3))
        self.assertIn(
            "failure-reason/git_error: exitCode must be an exit-code concept's number or 'agent', not 3",
            generate.problems(vocabulary),
        )

    def test_a_queue_status_that_isnt_a_slice_status_is_refused(self) -> None:
        vocabulary = planted(lambda v: concept(v, "decision/stop").update(queueStatus=["handoff-status/done"]))
        self.assertIn(
            "decision/stop: queueStatus must be a list of distinct slice-status concepts, not ['handoff-status/done']",
            generate.problems(vocabulary),
        )

    def test_a_dangling_broader_and_a_cycle_are_refused(self) -> None:
        dangling = planted(lambda v: concept(v, "lane").update(broader=["planted"]))
        self.assertIn("lane: broader names unknown concept 'planted'", generate.problems(dangling))
        cycle = planted(lambda v: concept(v, "slice").update(broader=["allowed-paths"]))
        self.assertIn("broader makes a cycle: slice -> allowed-paths -> slice", generate.problems(cycle))

    def test_a_definition_that_cant_be_a_table_cell_or_links_by_anchor_is_refused(self) -> None:
        piped = planted(lambda v: concept(v, "slice").update(definition="a | b"))
        self.assertIn("slice: a definition is one line, with any | escaped, so it fits a table cell", generate.problems(piped))
        anchored = planted(lambda v: concept(v, "slice").update(definition="See [this](#here)."))
        self.assertTrue(any("names its page" in problem for problem in generate.problems(anchored)))

    def test_malformed_values_are_reported_not_raised(self) -> None:
        numbered = planted(lambda v: concept(v, "slice").update(id=5))
        self.assertIn("<a concept>: the id must be a string matching " + generate.CONCEPT_ID.pattern, generate.problems(numbered))
        status = planted(lambda v: concept(v, "decision/stop").update(queueStatus=3))
        self.assertIn(
            "decision/stop: queueStatus must be a list of distinct slice-status concepts, not 3", generate.problems(status)
        )
        dotted = planted(
            lambda v: v["concepts"].append({**concept(v, "span-status/refused"), "id": "span-status/..", "notation": ".."})
        )
        self.assertTrue(any(problem.startswith("span-status/..: the id must") for problem in generate.problems(dotted)))

    def test_what_a_generated_table_shows_is_required(self) -> None:
        no_status = planted(lambda v: concept(v, "decision/stop").pop("queueStatus"))
        self.assertIn("decision/stop: a decision needs 'queueStatus'", generate.problems(no_status))
        no_exit = planted(lambda v: concept(v, "failure-reason/git_error").pop("exitCode"))
        self.assertIn("failure-reason/git_error: a failure-reason needs 'exitCode'", generate.problems(no_exit))

    def test_labels_that_break_a_table_cell_are_refused(self) -> None:
        for label in ("a | b", "a\nb"):
            with self.subTest(label=label):
                broken = planted(lambda v: concept(v, "slice").update(prefLabel=label))
                self.assertIn(
                    "slice: a prefLabel is one line, with any | escaped, so it fits a table cell", generate.problems(broken)
                )
        alt = planted(lambda v: concept(v, "slice").update(altLabel=["a|b"]))
        self.assertIn("slice: an altLabel is one line, with any | escaped, so it fits a table cell", generate.problems(alt))
        escaped_backslash = planted(lambda v: concept(v, "slice").update(definition="a \\\\| b"))
        self.assertTrue(generate.problems(escaped_backslash))
        escaped_pipe = planted(lambda v: concept(v, "slice").update(definition="a \\| b"))
        self.assertEqual(generate.problems(escaped_pipe), [])

    def test_an_anchor_link_in_any_spelling_is_refused(self) -> None:
        for target in ("#a", "<#a>", " #a"):
            with self.subTest(target=target):
                linked = planted(lambda v: concept(v, "slice").update(definition=f"See [x]({target})."))
                self.assertTrue(any("names its page" in problem for problem in generate.problems(linked)))

    def test_a_prefLabel_names_one_concept_in_its_family(self) -> None:
        doubled = planted(lambda v: concept(v, "slice-status/queued").update(prefLabel="done"))
        self.assertIn("done: the prefLabel is used twice in slice-status", generate.problems(doubled))
        # The same code in two families is two terms, told apart by their family.
        self.assertEqual(generate.problems(VOCABULARY), [])

    def test_a_duplicate_id_and_an_unknown_key_are_refused(self) -> None:
        doubled = planted(lambda v: v["concepts"].append(copy.deepcopy(concept(v, "slice"))))
        self.assertIn("slice: the id is used twice", generate.problems(doubled))
        extra = planted(lambda v: concept(v, "slice").update(colour="red"))
        self.assertIn("slice: unknown key 'colour'", generate.problems(extra))


class GeneratedPageTests(unittest.TestCase):
    def copy_pages(self, root: Path) -> None:
        for page in (*generate.PAGES, generate.GLOSSARY):
            (root / page).parent.mkdir(parents=True, exist_ok=True)
            (root / page).write_text((REPO_ROOT / page).read_text(encoding="utf-8"), encoding="utf-8")

    def test_a_page_edited_by_hand_is_out_of_date(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            self.copy_pages(root)
            page = root / "docs/reference/exit-codes.md"
            page.write_text(page.read_text(encoding="utf-8").replace("| `git_error` |", "| `git_failure` |"), encoding="utf-8")
            self.assertEqual(generate.stale(VOCABULARY, root), ["docs/reference/exit-codes.md: out of date"])
            self.assertEqual(generate.main(["--check"], root=root), 1)
            self.assertEqual(generate.main([], root=root), 0)
            self.assertEqual(generate.stale(VOCABULARY, root), [])

    def test_a_definition_changed_in_the_vocabulary_makes_every_page_that_shows_it_stale(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            self.copy_pages(root)
            vocabulary = planted(lambda v: concept(v, "proof-level/doc-only").update(definition="Planted."))
            self.assertEqual(
                generate.stale(vocabulary, root),
                ["docs/reference/glossary.md: out of date", "automation/README.md: out of date"],
            )

    def test_a_missing_region_and_a_linked_definition_outside_the_reference_are_refused(self) -> None:
        text = "# Page\n\n<!-- vocabulary:begin proof-level -->\n\nold\n\n<!-- vocabulary:end proof-level -->\n"
        filled, found = generate.fill(text, VOCABULARY, "automation/README.md")
        self.assertEqual(found, [])
        self.assertIn("- `doc-only`: documentation, policy, or contract text changed without executable proof.", filled)
        self.assertEqual(
            generate.fill("# Page\n", VOCABULARY, "automation/README.md")[1], ["automation/README.md: no 'proof-level' region"]
        )
        linked = planted(lambda v: concept(v, "proof-level/doc-only").update(definition="See [x](run-lanes.md)."))
        self.assertEqual(
            generate.fill(text, linked, "automation/README.md")[1],
            ["automation/README.md: proof-level/doc-only's definition links relative to docs/reference/"],
        )

    def test_a_consumer_gets_its_harness_guide_checked_and_no_glossary(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            guide = root / "automation/README.md"
            guide.parent.mkdir(parents=True)
            guide.write_text((REPO_ROOT / "automation/README.md").read_text(encoding="utf-8"), encoding="utf-8")
            self.assertEqual(generate.stale(VOCABULARY, root), [])
            guide.write_text(guide.read_text(encoding="utf-8").replace("physical device", "a device"), encoding="utf-8")
            self.assertEqual(generate.stale(VOCABULARY, root), ["automation/README.md: out of date"])
            self.assertEqual(generate.write(VOCABULARY, root), (["automation/README.md"], []))
            self.assertFalse((root / generate.GLOSSARY).exists())

    def test_the_proof_ladder_module_is_generated_and_its_drift_caught(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            module = root / generate.LADDER
            module.parent.mkdir(parents=True)
            self.assertEqual(generate.stale(VOCABULARY, root), [f"{generate.LADDER}: missing"])
            self.assertEqual(generate.write(VOCABULARY, root), ([generate.LADDER], []))
            self.assertEqual(generate.stale(VOCABULARY, root), [])
            namespace: dict[str, Any] = {}
            exec(module.read_text(encoding="utf-8"), namespace)
            self.assertEqual(namespace["PROOF_LEVELS"], tuple(generate.codes(VOCABULARY, "proof-level")))
            reordered = planted(lambda v: v["concepts"].reverse())
            self.assertEqual(generate.stale(reordered, root), [f"{generate.LADDER}: out of date"])
            module.write_text(module.read_text(encoding="utf-8").replace('    "doc-only",\n', "", 1), encoding="utf-8")
            self.assertEqual(generate.stale(VOCABULARY, root), [f"{generate.LADDER}: out of date"])

    def test_unreadable_terms_are_reported_not_raised(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            terms = Path(directory) / "terms.json"
            terms.write_text('{"concepts": [],}', encoding="utf-8")
            err = io.StringIO()
            with contextlib.redirect_stderr(err):
                self.assertEqual(generate.main(["--check"], terms=terms), 1)
            self.assertIn("Can't read", err.getvalue())

    def test_the_tables_render_codes_statuses_and_exit_codes(self) -> None:
        decisions = generate.render_region(VOCABULARY, "decision").splitlines()
        self.assertEqual(decisions[:2], ["| Decision | Queue status | Meaning |", "| --- | --- | --- |"])
        self.assertTrue(decisions[2].startswith("| `continue` | `done` | "))
        refusals = generate.render_region(VOCABULARY, "refusal-code")
        self.assertIn("| `queue_unreadable` | 1 | ", refusals)
        self.assertIn("| `active_slice` |  | ", refusals)
        rejects = generate.render_region(VOCABULARY, "evaluation-decision")
        self.assertIn("| `reject` | `blocked` or `failed` | ", rejects)

    def test_the_glossary_lists_every_concept_with_its_owner(self) -> None:
        page = generate.glossary(VOCABULARY)
        for item in VOCABULARY["concepts"]:
            with self.subTest(concept=item["id"]):
                self.assertIn(f"`{item.get('notation', item['id'])}`", page)
        self.assertIn("| Boundroom | `boundroom` | repo-automation |", page)
        self.assertIn(
            "| `agent_exit_nonzero` | The agent command exited with a code other than 0 or 124. | `failed` | the agent's own |",
            page,
        )


class JsonLdTests(unittest.TestCase):
    def test_every_concept_is_a_skos_concept_in_the_scheme(self) -> None:
        document = generate.jsonld(VOCABULARY)
        self.assertEqual(document["@context"]["prefLabel"], {"@id": "skos:prefLabel", "@language": "en"})
        self.assertEqual(document["@context"]["skos"], "http://www.w3.org/2004/02/skos/core#")
        scheme, *nodes = document["@graph"]
        self.assertEqual(scheme["type"], "skos:ConceptScheme")
        self.assertEqual(len(nodes), len(VOCABULARY["concepts"]))
        self.assertTrue(all(node["type"] == "skos:Concept" and node["inScheme"] == scheme["id"] for node in nodes))
        tops = {node["id"] for node in nodes if "topConceptOf" in node}
        self.assertEqual(tops, set(scheme["hasTopConcept"]))
        timeout = next(node for node in nodes if node["id"] == "failure-reason/agent_timeout")
        self.assertEqual(
            {key: timeout[key] for key in ("notation", "broader", "owner", "exitCode")},
            {
                "notation": "agent_timeout",
                "broader": ["failure-reason"],
                "owner": "docs/reference/exit-codes.md#failure-reasons",
                "exitCode": 124,
            },
        )

    def test_the_command_line_prints_it(self) -> None:
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            self.assertEqual(generate.main(["--jsonld"]), 0)
        self.assertEqual(json.loads(out.getvalue()), generate.jsonld(VOCABULARY))


if __name__ == "__main__":
    unittest.main()
