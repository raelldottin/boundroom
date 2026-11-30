"""Benchmark lanes F and G: the pure decisions, each tested by its output (SPEC-014 RA-LANE-010).

Nothing here starts a process, reads a clock or touches a file system, except the two snapshot
tests, which build a small tree in a temporary directory to read it back.
"""

from __future__ import annotations

import hashlib
import os
import subprocess
import tempfile
import unittest
from dataclasses import replace
from pathlib import Path
from typing import Any

from automation.benchmark import delegation
from automation.benchmark.adapter import build_slice_record
from automation.benchmark.instances import TaskSpec
from automation.schemas.models import SliceRecord
from automation.supervisor import lane_plan, policy

TASK = TaskSpec("owner__proj.abc1234", "owner/proj", "abc1234", "c", "easy")
COMPILE = "sh compile.sh"


def child(child_id: str, paths: list[str], depends_on: tuple[str, ...] = (), files: int = 5, validations=(COMPILE,)) -> dict:
    return {
        "child_id": child_id,
        "objective": f"build {child_id}",
        "allowed_paths": paths,
        "depends_on": list(depends_on),
        "max_files_changed": files,
        "required_validations": list(validations),
    }


def plan_of(*children: dict, **extra) -> dict:
    return {"children": list(children), **extra}


def parent(timeout: int = 1800) -> dict:
    return delegation.parent_record(TASK, delegation.delegation_for(timeout))


def state_of(*children: dict) -> lane_plan.DelegationState:
    parsed = lane_plan.parse_plan(plan_of(*children))
    assert isinstance(parsed, lane_plan.Plan)
    return lane_plan.begin(delegation.delegation_for(1800), parsed)


def done(child_id: str) -> lane_plan.ChildVerdict:
    return lane_plan.ChildVerdict(child_id=child_id, attempt_id=child_id, queue_status="done")


class BudgetTests(unittest.TestCase):
    """The planning session's share of B's wall-clock ceiling, and what each child is given."""

    def test_planning_gets_the_rpi_plan_phase_share_of_the_ceiling(self) -> None:
        self.assertEqual(600, delegation.planning_budget(3300))
        self.assertEqual(327, delegation.planning_budget(1800))
        self.assertEqual(1, delegation.planning_budget(1))

    def test_delegation_lets_a_child_have_everything_planning_left(self) -> None:
        self.assertEqual(
            lane_plan.Delegation(max_children=4, max_lanes=4, child_timeout_seconds=1800 - 327),
            delegation.delegation_for(1800),
        )

    def test_a_child_gets_its_round_share_of_what_is_left_never_above_the_cap(self) -> None:
        self.assertEqual(500, delegation.child_budget(remaining=1000, cap=900, rounds=2))
        self.assertEqual(900, delegation.child_budget(remaining=1000, cap=900, rounds=1))
        self.assertEqual(333, delegation.child_budget(remaining=1000, cap=900, rounds=3))

    def test_no_time_left_is_no_budget(self) -> None:
        self.assertEqual(0, delegation.child_budget(remaining=-5, cap=900, rounds=1))
        self.assertEqual(0, delegation.child_budget(remaining=0, cap=900, rounds=0))


class ParentRecordTests(unittest.TestCase):
    def test_the_parent_is_lane_bs_slice_with_the_benchmark_delegation(self) -> None:
        expected = build_slice_record(TASK) | {
            "delegation": {"max_children": 4, "max_lanes": 4, "child_timeout_seconds": 1473},
        }
        self.assertEqual(expected, parent())

    def test_the_parent_is_a_schema_valid_slice(self) -> None:
        self.assertTrue(policy.validate_document(parent(), SliceRecord).is_valid)


class PlanCheckTests(unittest.TestCase):
    """The live plan checks, with the benchmark's own owned paths and its one extra rule."""

    def check(self, raw, returncode: int = 0, status: str = "done", symlinked=frozenset()) -> delegation.PlanCheck:
        return delegation.check_benchmark_plan(raw, parent(), returncode, status, symlinked)

    def test_a_plan_inside_the_rules_is_valid(self) -> None:
        result = self.check(plan_of(child("lexer", ["src/lexer/"]), child("main", ["compile.sh", "main.c"], ("lexer",))))
        self.assertTrue(result.valid)
        self.assertEqual((), result.problems)
        assert result.plan is not None
        self.assertEqual(["lexer", "main"], [c.child_id for c in result.plan.children])

    def test_a_planner_that_did_not_exit_cleanly_has_no_valid_plan(self) -> None:
        result = self.check(plan_of(child("a", ["src/"])), returncode=124)
        self.assertFalse(result.valid)
        self.assertIsNone(result.plan)
        self.assertEqual(("the planning session exited 124, so its handoff is not a finished plan",), result.problems)

    def test_a_handoff_that_is_not_done_carries_no_plan(self) -> None:
        result = self.check(plan_of(child("a", ["src/"])), status="blocked")
        self.assertFalse(result.valid)
        self.assertEqual(("a lane plan needs a handoff whose status is done, not 'blocked'",), result.problems)

    def test_no_plan_at_all_is_an_invalid_plan_not_an_error(self) -> None:
        result = self.check(None, status=delegation.HANDOFF_MISSING)
        self.assertFalse(result.valid)
        self.assertIn("a lane plan needs a handoff whose status is done, not 'missing'", result.problems)
        self.assertTrue(any(problem.startswith("schema:") for problem in result.problems))

    def test_revise_after_is_refused_because_the_benchmark_runs_no_revision(self) -> None:
        result = self.check(plan_of(child("a", ["src/"]), child("b", ["lib/"]), revise_after=["a"]))
        self.assertEqual((delegation.NO_REVISION,), result.problems)

    def test_the_harness_artifact_directory_is_owned(self) -> None:
        result = self.check(plan_of(child("a", [".rpi/notes/"])))
        self.assertEqual(("child a: allowed path '.rpi/notes/' overlaps supervisor-owned path '.rpi/'",), result.problems)

    def test_boundroom_s_own_tree_is_not_owned_in_a_programbench_workspace(self) -> None:
        self.assertTrue(self.check(plan_of(child("a", ["automation/x/"]))).valid)

    def test_a_symlinked_path_is_refused(self) -> None:
        result = self.check(plan_of(child("a", ["src/"])), symlinked=frozenset({"src/"}))
        self.assertEqual(("child a: allowed path 'src/' reaches a symbolic link",), result.problems)

    def test_the_children_must_run_the_slices_validation(self) -> None:
        result = self.check(plan_of(child("a", ["src/"], validations=())))
        self.assertEqual(
            ("no child runs the slice's required validations 'sh compile.sh', which the parent's final check needs",),
            result.problems,
        )

    def test_more_children_than_the_delegation_allows_is_refused(self) -> None:
        result = self.check(plan_of(*(child(f"c{i}", [f"p{i}/"]) for i in range(5))))
        self.assertIn("the plan has 5 children, above the slice's max_children of 4", result.problems)


class SymlinkedPathsTests(unittest.TestCase):
    def test_paths_that_reach_a_symbolic_link_are_found_and_unsafe_paths_are_not_walked(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "real").mkdir()
            os.symlink(root / "real", root / "link")
            raw = plan_of(child("a", ["link/x/", "real/y/", "../escape/"]), {"child_id": 3})
            self.assertEqual(frozenset({"link/x/"}), delegation.symlinked_plan_paths(root, raw))

    def test_a_malformed_plan_names_none(self) -> None:
        self.assertEqual(frozenset(), delegation.symlinked_plan_paths(Path("/nonexistent"), "not a plan"))
        self.assertEqual(frozenset(), delegation.symlinked_plan_paths(Path("/nonexistent"), {"children": "x"}))


class AdmissionRoundsTests(unittest.TestCase):
    """How many rounds of children are left, under a lane's own number of slots."""

    def test_independent_children_take_one_round_in_parallel_and_one_each_in_series(self) -> None:
        state = state_of(child("a", ["a/"]), child("b", ["b/"]), child("c", ["c/"]))
        self.assertEqual(1, delegation.admission_rounds(state, slots=4))
        self.assertEqual(3, delegation.admission_rounds(state, slots=1))
        self.assertEqual(2, delegation.admission_rounds(state, slots=2))

    def test_a_dependency_chain_takes_a_round_per_link(self) -> None:
        state = state_of(child("a", ["a/"]), child("b", ["b/"], ("a",)), child("c", ["c/"], ("b",)))
        self.assertEqual(3, delegation.admission_rounds(state, slots=4))

    def test_overlapping_children_never_share_a_round(self) -> None:
        state = state_of(child("a", ["src/"]), child("b", ["src/b/"]))
        self.assertEqual(2, delegation.admission_rounds(state, slots=4))

    def test_running_children_count_as_finished(self) -> None:
        state = lane_plan.started(state_of(child("a", ["a/"]), child("b", ["b/"], ("a",))), ["a"])
        self.assertEqual(1, delegation.admission_rounds(state, slots=4))

    def test_nothing_pending_is_no_round(self) -> None:
        state = lane_plan.ended(lane_plan.started(state_of(child("a", ["a/"])), ["a"]), done("a"))
        self.assertEqual(0, delegation.admission_rounds(state, slots=4))

    def test_children_nothing_can_start_end_the_count(self) -> None:
        state = state_of(child("a", ["a/"]), child("b", ["b/"], ("a",)))
        stuck = replace(state, pending=("b",))  # a dropped, so b can never start
        self.assertEqual(0, delegation.admission_rounds(stuck, slots=4))


class OverlapHoldTests(unittest.TestCase):
    def test_a_child_whose_paths_overlap_an_earlier_one_is_held(self) -> None:
        state = state_of(child("a", ["src/"]), child("b", ["src/b/"]), child("c", ["lib/"]))
        self.assertEqual(("b",), delegation.overlap_held(state, slots=4))

    def test_a_child_held_behind_a_held_child_counts_too(self) -> None:
        state = lane_plan.started(state_of(child("a", ["src/"]), child("b", ["src/b/", "lib/"]), child("c", ["lib/x/"])), ["a"])
        self.assertEqual(("b", "c"), delegation.overlap_held(state, slots=4))

    def test_waiting_for_a_free_slot_is_not_an_overlap(self) -> None:
        state = lane_plan.started(state_of(child("a", ["a/"]), child("b", ["b/"])), ["a"])
        self.assertEqual((), delegation.overlap_held(state, slots=1))

    def test_nothing_pending_holds_nothing(self) -> None:
        state = lane_plan.started(state_of(child("a", ["a/"])), ["a"])
        self.assertEqual((), delegation.overlap_held(state, slots=4))


class SnapshotTests(unittest.TestCase):
    def test_a_snapshot_names_files_by_content_and_leaves_out_what_is_never_graded(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "src").mkdir()
            (root / "src" / "a.c").write_text("int a;\n", encoding="utf-8")
            (root / "compile.sh").write_text("cc src/a.c\n", encoding="utf-8")
            for excluded in (".git", ".rpi"):
                (root / excluded).mkdir()
                (root / excluded / "x").write_text("x", encoding="utf-8")
            (root / "executable").write_text("binary", encoding="utf-8")
            (root / "deep" / ".git").mkdir(parents=True)
            (root / "deep" / ".git" / "kept").write_text("k", encoding="utf-8")
            os.symlink("src/a.c", root / "alias")
            os.symlink("src", root / "dirlink")
            os.mkfifo(root / "pipe")
            snap = delegation.snapshot(root)
        self.assertEqual(
            ["alias", "compile.sh", "deep/.git/kept", "dirlink", "pipe", "src/a.c"],
            sorted(snap),
        )
        self.assertEqual("symlink:src/a.c", snap["alias"])
        self.assertEqual("symlink:src", snap["dirlink"])
        self.assertEqual(delegation.SPECIAL, snap["pipe"])
        self.assertEqual("sha256:" + hashlib.sha256(b"int a;\n").hexdigest(), snap["src/a.c"])

    def test_equal_content_gives_equal_entries(self) -> None:
        with tempfile.TemporaryDirectory() as one, tempfile.TemporaryDirectory() as two:
            Path(one, "f").write_text("same", encoding="utf-8")
            Path(two, "f").write_text("same", encoding="utf-8")
            Path(two, "g").write_text("other", encoding="utf-8")
            first, second = delegation.snapshot(Path(one)), delegation.snapshot(Path(two))
        self.assertEqual(first["f"], second["f"])
        self.assertNotEqual(second["f"], second["g"])


class ChangeTests(unittest.TestCase):
    def test_added_changed_and_deleted_paths_are_changes_and_unchanged_ones_are_not(self) -> None:
        base = {"same": "sha256:1", "edited": "sha256:2", "gone": "sha256:3"}
        after = {"same": "sha256:1", "edited": "sha256:9", "new": "sha256:4"}
        self.assertEqual(
            {"edited": "sha256:9", "gone": None, "new": "sha256:4"},
            delegation.diff_snapshots(base, after),
        )

    def test_a_path_changed_since_the_childs_base_conflicts(self) -> None:
        changes = {"a": "sha256:new", "b": "sha256:new", "c": None}
        base = {"a": "sha256:1", "b": "sha256:2", "c": "sha256:3"}
        current = {"a": "sha256:1", "b": "sha256:other", "d": "sha256:4"}
        self.assertEqual(("b", "c"), delegation.integration_conflicts(changes, base, current))


class JudgeChildTests(unittest.TestCase):
    """A child is judged on how its session ended, its scope, its file budget, and whether it lands cleanly."""

    CHILD = lane_plan.ChildPlan("lexer", "x", ("src/lexer/", "tests/lexer/"), (), 2, (COMPILE,))

    def judge(self, returncode=0, changes=None, conflicts=()) -> tuple[str, str]:
        return delegation.judge_child(returncode, changes or {}, self.CHILD, conflicts)

    def test_a_child_inside_its_rules_is_done(self) -> None:
        self.assertEqual(("", ""), self.judge(changes={"src/lexer/a.c": "sha256:1", "tests/lexer/t.c": None}))

    def test_a_child_that_changed_nothing_is_done(self) -> None:
        self.assertEqual(("", ""), self.judge())

    def test_a_timed_out_session_fails_as_the_supervisor_records_it(self) -> None:
        code, reason = self.judge(returncode=124, changes={"src/lexer/a.c": "sha256:1"})
        self.assertEqual("agent_timeout", code)
        self.assertEqual("child lexer's session exited 124", reason)

    def test_any_other_nonzero_exit_fails_the_child(self) -> None:
        self.assertEqual(("agent_exit_nonzero", "child lexer's session exited 3"), self.judge(returncode=3))

    def test_a_change_outside_the_childs_paths_fails_it(self) -> None:
        code, reason = self.judge(changes={"src/lexer/a.c": "sha256:1", "src/parser/p.c": "sha256:2", "README": None})
        self.assertEqual(delegation.OUT_OF_SCOPE, code)
        self.assertEqual("child lexer changed paths outside its allowed paths: README, src/parser/p.c", reason)

    def test_more_files_than_its_budget_fails_it(self) -> None:
        changes = {f"src/lexer/{n}.c": "sha256:1" for n in "abc"}
        self.assertEqual(
            (delegation.FILE_BUDGET, "child lexer changed 3 files, above its max_files_changed of 2"),
            self.judge(changes=changes),
        )

    def test_exactly_its_budget_is_allowed(self) -> None:
        self.assertEqual(("", ""), self.judge(changes={"src/lexer/a.c": "sha256:1", "src/lexer/b.c": "sha256:1"}))

    def test_a_link_or_special_file_is_refused(self) -> None:
        code, reason = self.judge(
            changes={"src/lexer/l": "symlink:/etc/passwd", "src/lexer/p": delegation.SPECIAL, "src/lexer/h": delegation.HARD_LINK}
        )
        self.assertEqual(delegation.REFUSED_ENTRY, code)
        self.assertEqual(
            "child lexer left entries that aren't single-name regular files: src/lexer/h, src/lexer/l, src/lexer/p", reason
        )

    def test_a_conflict_fails_it(self) -> None:
        self.assertEqual(
            ("lane_integration_conflict", "child lexer changed paths that changed since it started: src/lexer/a.c"),
            self.judge(changes={"src/lexer/a.c": "sha256:1"}, conflicts=("src/lexer/a.c",)),
        )

    def test_the_session_outranks_every_later_gate(self) -> None:
        self.assertEqual("agent_timeout", self.judge(returncode=124, changes={"README": None}, conflicts=("README",))[0])

    def test_scope_outranks_the_budget(self) -> None:
        changes = {"README": None, **{f"src/lexer/{n}.c": "sha256:1" for n in "abc"}}
        self.assertEqual(delegation.OUT_OF_SCOPE, self.judge(changes=changes)[0])


class ReportTests(unittest.TestCase):
    """What a cell records about its delegation: true wall time apart from the sum of session times."""

    def report(self, **overrides) -> dict:
        base: dict[str, Any] = dict(
            lane="F",
            slots=4,
            delegation_settings=delegation.delegation_for(1800),
            wall_ceiling_seconds=1800,
            planning_budget_seconds=327,
            planning_seconds=100.0,
            plan_check=delegation.PlanCheck(None, ("schema: x",)),
            raw_plan={"children": []},
            children=(),
            held_by_overlap=(),
            max_concurrent_children=0,
            wall_seconds=101.25,
            outcome=delegation.PLAN_INVALID,
            reason="schema: x",
        )
        return delegation.delegation_report(**(base | overrides))

    def test_an_invalid_plan_is_a_recorded_outcome(self) -> None:
        report = self.report()
        self.assertEqual(delegation.PLAN_INVALID, report["outcome"])
        self.assertFalse(report["plan_valid"])
        self.assertEqual(["schema: x"], report["plan_problems"])
        self.assertEqual({"children": []}, report["plan"])
        self.assertEqual(0, report["children_planned"])
        self.assertEqual(0, report["children_run"])

    def test_wall_time_is_measured_not_the_sum_of_sessions(self) -> None:
        children = (
            delegation.ChildRecord("a", ("a/",), (), "done", budget_seconds=1400, seconds=300.0, returncode=0, files_changed=2),
            delegation.ChildRecord("b", ("b/",), (), "done", budget_seconds=1400, seconds=500.0, returncode=0, files_changed=1),
        )
        report = self.report(
            plan_check=delegation.PlanCheck(None, ()),
            children=children,
            wall_seconds=610.0,
            max_concurrent_children=2,
            outcome=delegation.DONE,
            reason="",
        )
        self.assertEqual(610.0, report["wall_seconds"])
        self.assertEqual(900.0, report["session_seconds"])
        self.assertEqual(327 + 1400 + 1400, report["session_budget_seconds"])
        self.assertEqual(1800, report["wall_ceiling_seconds"])
        self.assertEqual(2, report["children_run"])
        self.assertEqual(2, report["max_concurrent_children"])

    def test_children_that_never_started_are_planned_but_not_run(self) -> None:
        plan = lane_plan.parse_plan(plan_of(child("a", ["a/"]), child("b", ["b/"], ("a",))))
        assert isinstance(plan, lane_plan.Plan)
        ran = delegation.ChildRecord("a", ("a/",), (), "failed", budget_seconds=700, seconds=10.0, returncode=124)
        report = self.report(
            plan_check=delegation.PlanCheck(plan, ()),
            children=(ran,),
            held_by_overlap=("b",),
            outcome=delegation.CHILD_FAILED,
            reason="agent_timeout",
        )
        self.assertTrue(report["plan_valid"])
        self.assertEqual(2, report["children_planned"])
        self.assertEqual(1, report["children_run"])
        self.assertEqual(0, report["children_done"])
        self.assertEqual(["b"], report["children_held_by_overlap"])
        self.assertEqual("agent_timeout", report["reason"])
        self.assertEqual(
            {"max_children": 4, "max_lanes": 4, "child_timeout_seconds": 1473, "slots": 4, "parallel": True},
            report["settings"],
        )

    def test_lane_g_reports_one_slot_and_no_parallelism(self) -> None:
        report = self.report(lane="G", slots=1)
        self.assertEqual({"slots": 1, "parallel": False}, {k: report["settings"][k] for k in ("slots", "parallel")})


class ReviewFixTests(unittest.TestCase):
    """Decisions added after review: holds only while a slot is free, ignored files, the cell's code and validity."""

    def test_no_overlap_hold_while_every_slot_is_taken(self) -> None:
        state = lane_plan.started(state_of(child("a", ["src/"]), child("b", ["src/b/"]), child("c", ["x/"])), ["a"])
        self.assertEqual((), delegation.overlap_held(state, slots=1))
        self.assertEqual(("b",), delegation.overlap_held(state, slots=2))

    def test_waiting_for_a_slot_beside_a_free_one_is_no_overlap(self) -> None:
        state = lane_plan.started(state_of(child("a", ["a/"]), child("b", ["b/"]), child("c", ["c/"])), ["a"])
        self.assertEqual((), delegation.overlap_held(state, slots=2))

    def test_no_overlap_hold_once_a_child_failed(self) -> None:
        state = lane_plan.started(state_of(child("a", ["src/"]), child("b", ["src/b/"]), child("c", ["x/"])), ["a", "c"])
        failed = lane_plan.ended(state, lane_plan.ChildVerdict("c", "c", "failed", code="agent_timeout"))
        self.assertEqual((), delegation.overlap_held(failed, slots=4))

    def test_an_ignored_path_is_no_change(self) -> None:
        base = {"src/a.c": "sha256:1", "build/old.o": "sha256:2"}
        after = {"src/a.c": "sha256:9", "build/new.o": "sha256:3"}
        self.assertEqual(
            {"src/a.c": "sha256:9"},
            delegation.diff_snapshots(base, after, ignored=frozenset({"build/old.o", "build/new.o"})),
        )

    def test_the_cells_return_code(self) -> None:
        self.assertEqual(0, delegation.cell_returncode(delegation.DONE, [0, 124]))
        self.assertEqual(124, delegation.cell_returncode(delegation.CHILD_FAILED, [0, 124, 3]))
        self.assertEqual(1, delegation.cell_returncode(delegation.PLAN_INVALID, [0]))
        self.assertEqual(1, delegation.cell_returncode(delegation.CHILD_FAILED, []))

    def test_only_the_harness_s_own_failures_take_a_cell_out_of_the_comparison(self) -> None:
        def record(code: str) -> delegation.ChildRecord:
            return delegation.ChildRecord("a", ("a/",), (), "failed", code=code)

        self.assertTrue(delegation.harness_failed(delegation.STALLED, ()))
        self.assertTrue(delegation.harness_failed(delegation.CHILD_FAILED, (record(delegation.SUPERVISOR_ERROR),)))
        for code in ("agent_timeout", delegation.OUT_OF_SCOPE, delegation.WALL_CEILING):
            with self.subTest(code=code):
                self.assertFalse(delegation.harness_failed(delegation.CHILD_FAILED, (record(code),)))
        self.assertFalse(delegation.harness_failed(delegation.PLAN_INVALID, ()))


class EntryTests(unittest.TestCase):
    """What the shell reads off the file system: one file's entry, a few named files, and Git's ignore rules."""

    def test_a_file_with_two_names_is_a_hard_link_not_content(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "a.c").write_text("x", encoding="utf-8")
            os.link(root / "a.c", root / "b.c")
            self.assertEqual({"a.c": delegation.HARD_LINK, "b.c": delegation.HARD_LINK}, delegation.snapshot(root))

    def test_entries_at_reads_only_the_named_paths_that_exist(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "dir").mkdir()
            (root / "a.c").write_text("a", encoding="utf-8")
            (root / "b.c").write_text("b", encoding="utf-8")
            os.symlink("a.c", root / "l")
            found = delegation.entries_at(root, ["a.c", "l", "dir", "gone.c"])
        self.assertEqual(["a.c", "l"], sorted(found))
        self.assertEqual("symlink:a.c", found["l"])

    def test_git_reports_what_the_ignore_rules_ignore(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            subprocess.run(["git", "init", "--quiet", str(root)], check=True)
            (root / ".gitignore").write_text("build/\n*.o\n", encoding="utf-8")
            (root / "build").mkdir()
            (root / "build" / "out").write_text("x", encoding="utf-8")
            (root / "src").mkdir()
            (root / "src" / "a.o").write_text("x", encoding="utf-8")
            (root / "src" / "a.c").write_text("x", encoding="utf-8")
            self.assertEqual(frozenset({"build/out", "src/a.o"}), delegation.ignored_paths(root))

    def test_outside_a_git_checkout_nothing_is_ignored(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            (Path(tmp) / ".gitignore").write_text("*\n", encoding="utf-8")
            (Path(tmp) / "a.c").write_text("x", encoding="utf-8")
            self.assertEqual(frozenset(), delegation.ignored_paths(Path(tmp) / "not-a-dir"))


if __name__ == "__main__":
    unittest.main()
