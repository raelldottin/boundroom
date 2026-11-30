"""Benchmark lanes F and G end to end, through the real adapter (SPEC-014 RA-LANE-010).

Only the agent CLI is doubled (``PlanningAgent``, at the adapter's runner seam), and the clock
where a test asserts a time. Workspaces, the plan checks, admission, judging and landing are the
real ones, on a temporary directory.
"""

from __future__ import annotations

import json
import os
import shlex
import subprocess
import sys
import tarfile
import tempfile
import threading
import unittest
from concurrent.futures import Executor, Future
from dataclasses import replace
from pathlib import Path
from typing import Any, Callable, Mapping, Optional

from automation.benchmark import delegation
from automation.benchmark import lanes as lanes_module
from automation.benchmark import run as run_module
from automation.benchmark.adapter import (
    LANES_DIR,
    SupervisorAgentAdapter,
    _default_command_template,
    build_context_bundle,
    build_queue_data,
)
from automation.benchmark.lanes import Cell
from automation.benchmark.scoring import EffectivenessReport, InstanceScore
from automation.benchmark.strategies import (
    ALL_LANES,
    DELEGATION_LANES,
    RPI_DIR,
    TREATMENT_INVALID,
    TREATMENT_VALID,
    ExecutionContext,
    StrategyResult,
    agent_workspace_for,
    build_strategy,
)
from automation.benchmark.witness import SESSIONS_DIR_ENV
from automation.supervisor import lane_plan
from automation.supervisor.run_next import render_prompt
from automation.tests.test_benchmark_lanes import REPO_ROOT, TASK, TempDirCase, _helper_dir, temporary_files_in

COMPILE = "sh compile.sh"
NO_HANDOFF = object()


def child(child_id: str, paths: list[str], depends_on: tuple[str, ...] = (), files: int = 5, validations=(COMPILE,)) -> dict:
    return {
        "child_id": child_id,
        "objective": f"OBJECTIVE-{child_id}",
        "allowed_paths": paths,
        "depends_on": list(depends_on),
        "max_files_changed": files,
        "required_validations": list(validations),
    }


TWO_INDEPENDENT = {"children": [child("a", ["src/a/"]), child("b", ["src/b/"])]}
CHAIN = {"children": [child("lexer", ["src/lexer/"], validations=()), child("main", ["compile.sh", "main.c"], ("lexer",))]}


class ManualClock:
    """Monotonic seconds that move only when a session says so, from any thread."""

    def __init__(self) -> None:
        self._now = 0.0
        self._lock = threading.Lock()

    def __call__(self) -> float:
        with self._lock:
            return self._now

    def advance(self, seconds: float) -> None:
        with self._lock:
            self._now += seconds


class PlanningAgent:
    """Stands in for the agent CLI in lanes F and G.

    The planning session writes its handoff, with ``plan`` as its ``lane_plan``, and whatever
    ``planner_writes`` names into the workspace. Each child session writes ``child_files[child_id]``
    (``None`` deletes the path) and exits with ``returncodes`` of its phase. ``during`` runs inside
    each child session, for a test that needs children to meet or the clock to move.
    """

    def __init__(
        self,
        plan: Any = TWO_INDEPENDENT,
        child_files: Optional[Mapping[str, Mapping[str, Optional[str]]]] = None,
        returncodes: Optional[Mapping[str, int]] = None,
        planner_writes: Optional[Mapping[str, str]] = None,
        status: str = "done",
        clock: Optional[ManualClock] = None,
        planning_seconds: float = 0.0,
        child_seconds: float = 0.0,
        during: Optional[Callable[[str, Path], None]] = None,
    ) -> None:
        self.plan = plan
        self.child_files = (
            child_files if child_files is not None else {"a": {"src/a/a.c": "int a;\n"}, "b": {"src/b/b.c": "int b;\n"}}
        )
        self.returncodes = dict(returncodes or {})
        self.planner_writes = dict(planner_writes or {})
        self.status = status
        self.clock = clock
        self.planning_seconds = planning_seconds
        self.child_seconds = child_seconds
        self.during = during
        self.sessions: list[dict[str, Any]] = []
        self._lock = threading.Lock()
        self._in_flight = 0
        self.most_in_flight = 0

    def __call__(self, command: str, workspace: Path, env: Mapping[str, str], timeout: int) -> int:
        argv = shlex.split(command)
        options = dict(zip(argv, argv[1:]))
        phase = options["--slice-id"].split(":", 1)[1]
        with self._lock:
            self._in_flight += 1
            self.most_in_flight = max(self.most_in_flight, self._in_flight)
            self.sessions.append(
                {
                    "phase": phase,
                    "prompt": Path(options["--prompt-file"]).read_text(encoding="utf-8"),
                    "timeout": timeout,
                    "workspace": workspace,
                    # What the session found in its workspace, less Git's and the harness's own directories.
                    "seen": sorted(
                        p.relative_to(workspace).as_posix()
                        for p in workspace.rglob("*")
                        if not {".git", RPI_DIR} & set(p.relative_to(workspace).parts)
                    ),
                    "handoff": options["--handoff-file"],
                }
            )
        try:
            if phase == delegation.PLANNING_PHASE:
                self._plan(workspace, Path(options["--handoff-file"]))
            else:
                self._child(phase[len(delegation.CHILD_PHASE_PREFIX) :], workspace)
            return self.returncodes.get(phase, 0)
        finally:
            with self._lock:
                self._in_flight -= 1

    def _plan(self, workspace: Path, handoff: Path) -> None:
        for path, text in self.planner_writes.items():
            (workspace / path).parent.mkdir(parents=True, exist_ok=True)
            (workspace / path).write_text(text, encoding="utf-8")
        if self.plan is not NO_HANDOFF:
            handoff.write_text(json.dumps({"status": self.status, "lane_plan": self.plan}), encoding="utf-8")
        if self.clock is not None:
            self.clock.advance(self.planning_seconds)

    def _child(self, child_id: str, workspace: Path) -> None:
        if self.during is not None:
            self.during(child_id, workspace)
        elif self.clock is not None:
            self.clock.advance(self.child_seconds)
        for path, text in self.child_files.get(child_id, {}).items():
            target = workspace / path
            if text is None:
                target.unlink()
                continue
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_text(text, encoding="utf-8")

    def phases(self) -> list[str]:
        return [session["phase"] for session in self.sessions]

    def session(self, phase: str) -> dict[str, Any]:
        return next(session for session in self.sessions if session["phase"] == phase)


class InOrder(Executor):
    """Runs each submitted session at once, in the calling thread: children in a set order, for exact assertions."""

    def submit(self, fn, /, *args, **kwargs):
        future: Future = Future()
        try:
            future.set_result(fn(*args, **kwargs))
        except BaseException as error:  # noqa: BLE001 - handed to the future, as a pool would
            future.set_exception(error)
        return future


def in_order(_workers: int) -> Executor:
    return InOrder()


class Clocked:
    """The lane's own strategy, on a test's clock: the adapter builds the context, and the clock is all this changes."""

    def __init__(self, inner: delegation.DelegationStrategy, clock: Callable[[], float]) -> None:
        self.inner, self.clock, self.name = inner, clock, inner.name

    def execute(self, ctx: ExecutionContext):
        return self.inner.execute(replace(ctx, clock=self.clock))


def run_delegation(lane: str, agent: PlanningAgent, timeout: int = 1800, executor=in_order, clock=None, before=None):
    """Drive lane F or G through the real adapter; return (result, out_tar). ``before`` gets the cell's directory first."""
    strategy: Any = delegation.DelegationStrategy(lane, parallel=(lane == "F"), executor=executor)
    if clock is not None:
        strategy = Clocked(strategy, clock)
    adapter = SupervisorAgentAdapter(repo_root=REPO_ROOT, runner=agent, timeout_seconds=timeout, strategy=strategy)
    root = _helper_dir(f"lane-{lane}-")
    out_tar = root / "submission.tar.gz"
    if before is not None:
        before(root)
    with temporary_files_in(root):
        result = adapter.produce_submission(TASK, out_tar)
    return result, out_tar


def submitted(out_tar: Path) -> dict[str, str]:
    """Every file the submission holds, by name, as text."""
    files = {}
    with tarfile.open(out_tar) as tar:
        for member in tar.getmembers():
            handle = tar.extractfile(member) if member.isfile() else None
            if handle is not None:
                files[member.name] = handle.read().decode("utf-8")
    return files


def report(result) -> dict[str, Any]:
    return result.strategy.delegation


class PlanThenChildrenTests(TempDirCase):
    def test_lane_f_plans_once_then_lands_every_child_in_the_submission(self) -> None:
        agent = PlanningAgent(
            CHAIN, child_files={"lexer": {"src/lexer/lex.c": "LEX\n"}, "main": {"main.c": "MAIN\n", "compile.sh": "cc\n"}}
        )
        result, out_tar = run_delegation("F", agent)
        self.assertEqual(["plan", "child-lexer", "child-main"], agent.phases())
        self.assertEqual({"src/lexer/lex.c": "LEX\n", "main.c": "MAIN\n", "compile.sh": "cc\n"}, submitted(out_tar))
        self.assertEqual(delegation.DONE, report(result)["outcome"])
        self.assertTrue(report(result)["plan_valid"])
        self.assertEqual((2, 2, 2), tuple(report(result)[k] for k in ("children_planned", "children_run", "children_done")))
        self.assertEqual(0, result.returncode)
        self.assertEqual(TREATMENT_VALID, result.strategy.treatment_validity)

    def test_a_child_starts_from_what_landed_before_it(self) -> None:
        agent = PlanningAgent(CHAIN, child_files={"lexer": {"src/lexer/lex.c": "LEX\n"}, "main": {"main.c": "MAIN\n"}})
        run_delegation("F", agent)
        self.assertEqual([], agent.session("child-lexer")["seen"])
        self.assertEqual(["src", "src/lexer", "src/lexer/lex.c"], agent.session("child-main")["seen"])

    def test_parallel_children_start_from_the_same_base_and_serial_ones_do_not(self) -> None:
        parallel = PlanningAgent()
        run_delegation("F", parallel)
        self.assertEqual([], parallel.session("child-b")["seen"])
        serial = PlanningAgent()
        run_delegation("G", serial)
        self.assertEqual(["src", "src/a", "src/a/a.c"], serial.session("child-b")["seen"])

    def test_each_child_runs_in_its_own_workspace_under_the_run_directory_removed_once_it_lands(self) -> None:
        agent = PlanningAgent()
        result, out_tar = run_delegation("F", agent)
        lanes_root = (out_tar.parent / LANES_DIR).resolve()
        self.assertEqual(lanes_root / "a" / "workspace", agent.session("child-a")["workspace"])
        self.assertEqual(lanes_root / "b" / "workspace", agent.session("child-b")["workspace"])
        self.assertNotEqual(result.workspace, agent.session("child-a")["workspace"])
        self.assertEqual([], sorted(lanes_root.iterdir()))
        self.assertEqual(["", ""], [child["workspace"] for child in report(result)["children"]])

    def test_the_child_prompt_is_the_one_run_lanes_renders(self) -> None:
        agent = PlanningAgent(CHAIN)
        run_delegation("F", agent)
        settings = delegation.delegation_for(1800)
        parent = delegation.parent_record(TASK, settings)
        bundle = build_context_bundle(build_queue_data(parent, "unused", 1800), parent)
        plan = lane_plan.parse_plan(CHAIN)
        assert isinstance(plan, lane_plan.Plan)
        lexer = plan.children[0]
        record = lane_plan.child_record(parent, lexer)
        session = agent.session("child-lexer")
        expected = (
            render_prompt(REPO_ROOT, record, lane_plan.child_bundle(bundle, record), Path(session["handoff"])).rstrip()
            + "\n\n"
            + lane_plan.child_brief(parent, lexer)
        )
        self.assertEqual(expected, session["prompt"])
        self.assertIn('"OBJECTIVE-lexer"', session["prompt"])

    def test_the_planning_prompt_is_lane_bs_slice_with_the_delegation_brief_and_the_same_for_f_and_g(self) -> None:
        f_agent, g_agent = PlanningAgent(), PlanningAgent()
        run_delegation("F", f_agent)
        run_delegation("G", g_agent)
        parent = delegation.parent_record(TASK, delegation.delegation_for(1800))
        bundle = build_context_bundle(build_queue_data(parent, "unused", 1800), parent)
        session = f_agent.session("plan")
        rendered = render_prompt(REPO_ROOT, parent, bundle, Path(session["handoff"])).rstrip()
        self.assertTrue(session["prompt"].startswith(rendered + "\n\n" + lane_plan.planning_brief(parent).rstrip()))
        self.assertIn("## Benchmark lane: split the work", session["prompt"])
        g_prompt = g_agent.session("plan")["prompt"].replace(g_agent.session("plan")["handoff"], "<handoff>")
        self.assertEqual(session["prompt"].replace(session["handoff"], "<handoff>"), g_prompt)


class PlanValidityTests(TempDirCase):
    def test_an_invalid_plan_is_a_recorded_outcome_and_no_child_runs(self) -> None:
        agent = PlanningAgent({"children": [child("a", [".rpi/x/"])]})
        result, out_tar = run_delegation("F", agent)
        self.assertEqual(["plan"], agent.phases())
        self.assertEqual(delegation.PLAN_INVALID, report(result)["outcome"])
        self.assertFalse(report(result)["plan_valid"])
        self.assertEqual(
            ["child a: allowed path '.rpi/x/' overlaps supervisor-owned path '.rpi/'"],
            report(result)["plan_problems"],
        )
        self.assertEqual({"children": [child("a", [".rpi/x/"])]}, report(result)["plan"])
        self.assertEqual({}, submitted(out_tar))
        self.assertEqual(1, result.returncode)
        # The treatment ran: a plan that broke the rules is what this lane measures, not a cell to drop.
        self.assertEqual(TREATMENT_VALID, result.strategy.treatment_validity)

    def test_no_handoff_is_an_invalid_plan(self) -> None:
        result, _ = run_delegation("G", PlanningAgent(NO_HANDOFF))
        self.assertEqual(delegation.PLAN_INVALID, report(result)["outcome"])
        self.assertIn("a lane plan needs a handoff whose status is done, not 'missing'", report(result)["plan_problems"])

    def test_a_blocked_handoff_is_an_invalid_plan(self) -> None:
        result, _ = run_delegation("F", PlanningAgent(status="blocked"))
        self.assertEqual(["a lane plan needs a handoff whose status is done, not 'blocked'"], report(result)["plan_problems"])

    def test_a_planner_that_timed_out_hands_over_no_plan(self) -> None:
        result, _ = run_delegation("F", PlanningAgent(returncodes={"plan": 124}))
        self.assertEqual(delegation.PLAN_INVALID, report(result)["outcome"])
        self.assertEqual(124, result.returncode)

    def test_what_the_planner_writes_in_the_workspace_never_reaches_a_child_or_the_submission(self) -> None:
        agent = PlanningAgent(planner_writes={"main.c": "PLANNER WROTE THIS\n", "src/a/a.c": "PLANNER\n"})
        result, out_tar = run_delegation("F", agent)
        self.assertEqual([], agent.session("child-a")["seen"])
        self.assertNotIn("main.c", submitted(out_tar))
        self.assertEqual("int a;\n", submitted(out_tar)["src/a/a.c"])
        self.assertEqual(("main.c", "src", "src/a", "src/a/a.c"), result.strategy.phases[0].discarded)


class ChildGateTests(TempDirCase):
    def test_a_child_outside_its_paths_fails_the_parent_lands_nothing_and_keeps_its_workspace(self) -> None:
        agent = PlanningAgent(
            CHAIN, child_files={"lexer": {"src/lexer/lex.c": "LEX\n", "README": "x\n"}, "main": {"main.c": "MAIN\n"}}
        )
        result, out_tar = run_delegation("F", agent)
        self.assertEqual(["plan", "child-lexer"], agent.phases())
        self.assertEqual({}, submitted(out_tar))
        self.assertEqual(
            (delegation.CHILD_FAILED, delegation.OUT_OF_SCOPE), (report(result)["outcome"], report(result)["reason"])
        )
        lexer = report(result)["children"][0]
        self.assertEqual(("failed", False, 2), (lexer["verdict"], lexer["integrated"], lexer["files_changed"]))
        self.assertTrue(Path(lexer["workspace"], "README").is_file())

    def test_a_timed_out_child_fails_the_parent_while_a_sibling_already_running_still_lands(self) -> None:
        result, out_tar = run_delegation("F", PlanningAgent(returncodes={"child-a": 124}))
        self.assertEqual({"src/b/b.c": "int b;\n"}, submitted(out_tar))
        self.assertEqual((delegation.CHILD_FAILED, "agent_timeout"), (report(result)["outcome"], report(result)["reason"]))
        self.assertEqual(124, result.returncode)
        self.assertEqual([1, 1], [len([c for c in report(result)["children"] if c["verdict"] == v]) for v in ("failed", "done")])

    def test_a_child_that_leaves_a_link_is_refused(self) -> None:
        def link(child_id: str, workspace: Path) -> None:
            (workspace / "src" / "a").mkdir(parents=True)
            os.symlink("/etc/hosts", workspace / "src" / "a" / "hosts")

        result, out_tar = run_delegation("G", PlanningAgent(during=link))
        self.assertEqual(delegation.REFUSED_ENTRY, report(result)["reason"])
        self.assertNotIn("src/a/hosts", submitted(out_tar))

    def test_a_runner_that_raises_fails_its_child_not_the_cell(self) -> None:
        def explode(child_id: str, workspace: Path) -> None:
            if child_id == "a":
                raise RuntimeError("runner broke")

        result, out_tar = run_delegation("G", PlanningAgent(during=explode))
        self.assertEqual(
            (delegation.CHILD_FAILED, delegation.SUPERVISOR_ERROR), (report(result)["outcome"], report(result)["reason"])
        )
        self.assertIn("RuntimeError: runner broke", report(result)["children"][0]["reason"])
        self.assertEqual(["plan"], [phase.phase for phase in result.strategy.phases])

    def test_a_later_child_may_delete_what_an_earlier_one_landed(self) -> None:
        plan = {"children": [child("a", ["src/a/"]), child("b", ["src/"], ("a",))]}
        files = {"a": {"src/a/a.c": "A\n"}, "b": {"src/a/a.c": None, "src/b.c": "B\n"}}
        result, out_tar = run_delegation("F", PlanningAgent(plan, child_files=files))
        self.assertEqual({"src/b.c": "B\n"}, submitted(out_tar))
        self.assertFalse((result.workspace / "src" / "a").exists())

    def test_overlapping_children_are_held_back_and_counted(self) -> None:
        plan = {"children": [child("a", ["src/"]), child("b", ["src/b/"]), child("c", ["lib/"])]}
        files = {"a": {"src/a.c": "A\n"}, "b": {"src/b/b.c": "B\n"}, "c": {"lib/c.c": "C\n"}}
        result, out_tar = run_delegation("F", PlanningAgent(plan, child_files=files))
        self.assertEqual(["b"], report(result)["children_held_by_overlap"])
        self.assertEqual(["plan", "child-a", "child-c", "child-b"], [p.phase for p in result.strategy.phases])
        self.assertEqual({"src/a.c": "A\n", "src/b/b.c": "B\n", "lib/c.c": "C\n"}, submitted(out_tar))


class TimeTests(TempDirCase):
    def test_f_gives_each_parallel_child_the_remainder_and_g_shares_it_out(self) -> None:
        clock = ManualClock()
        f_agent = PlanningAgent(clock=clock, planning_seconds=27, child_seconds=100)
        f_result, _ = run_delegation("F", f_agent, clock=clock)
        self.assertEqual([1473, 1473], [f_agent.session(f"child-{c}")["timeout"] for c in "ab"])
        self.assertEqual(327, f_agent.session("plan")["timeout"])

        clock = ManualClock()
        g_agent = PlanningAgent(clock=clock, planning_seconds=27, child_seconds=100)
        g_result, _ = run_delegation("G", g_agent, clock=clock)
        # 1773 seconds are left after planning: half to the first child, then all but its 100 to the second, capped.
        self.assertEqual([886, 1473], [g_agent.session(f"child-{c}")["timeout"] for c in "ab"])
        self.assertEqual(327 + 886 + 1473, report(g_result)["session_budget_seconds"])
        self.assertEqual(327 + 1473 + 1473, report(f_result)["session_budget_seconds"])

    def test_a_dependency_chain_in_f_shares_the_remainder_by_rounds(self) -> None:
        clock = ManualClock()
        agent = PlanningAgent(CHAIN, child_files={"lexer": {}, "main": {}}, clock=clock, planning_seconds=27, child_seconds=100)
        run_delegation("F", agent, clock=clock)
        self.assertEqual([886, 1473], [agent.session(f"child-{c}")["timeout"] for c in ("lexer", "main")])

    def test_a_child_with_no_time_left_does_not_run(self) -> None:
        clock = ManualClock()
        agent = PlanningAgent(clock=clock, planning_seconds=1900)
        result, _ = run_delegation("G", agent, clock=clock)
        self.assertEqual(["plan"], agent.phases())
        self.assertEqual(
            (delegation.CHILD_FAILED, delegation.WALL_CEILING), (report(result)["outcome"], report(result)["reason"])
        )
        self.assertEqual(0, report(result)["children_run"])

    def test_measured_wall_time_is_not_the_sum_of_session_times_when_children_overlap(self) -> None:
        clock = ManualClock()
        met, done = threading.Barrier(2, timeout=30), threading.Barrier(2, timeout=30)

        def together(child_id: str, workspace: Path) -> None:
            if met.wait() == 0:  # both sessions are running: one of them moves the clock for both
                clock.advance(100)
            done.wait()

        agent = PlanningAgent(clock=clock, planning_seconds=10, during=together)
        result, _ = run_delegation("F", agent, executor=delegation._threads, clock=clock)
        self.assertEqual(2, agent.most_in_flight)
        self.assertEqual(110.0, report(result)["wall_seconds"])
        self.assertEqual(210.0, report(result)["session_seconds"])
        self.assertEqual(2, report(result)["max_concurrent_children"])
        self.assertEqual({"src/a/a.c": "int a;\n", "src/b/b.c": "int b;\n"}, submitted(result.tar_path))

    def test_g_runs_one_child_at_a_time_on_real_threads(self) -> None:
        clock = ManualClock()
        agent = PlanningAgent(clock=clock, planning_seconds=10, child_seconds=100)
        result, _ = run_delegation("G", agent, executor=delegation._threads, clock=clock)
        self.assertEqual(1, agent.most_in_flight)
        self.assertEqual(210.0, report(result)["wall_seconds"])
        self.assertEqual(210.0, report(result)["session_seconds"])
        self.assertEqual(1, report(result)["max_concurrent_children"])


class HarnessFailureTests(TempDirCase):
    """What goes wrong on the harness's side fails one child and is recorded; it never stops the matrix."""

    def test_a_child_whose_workspace_cannot_be_made_fails_and_the_cell_is_recorded(self) -> None:
        agent = PlanningAgent()
        result, out_tar = run_delegation("G", agent, before=lambda cell: (cell / LANES_DIR / "a").mkdir(parents=True))
        self.assertEqual(["plan"], agent.phases())
        self.assertEqual(
            (delegation.CHILD_FAILED, delegation.SUPERVISOR_ERROR), (report(result)["outcome"], report(result)["reason"])
        )
        self.assertIn("child a's workspace couldn't be made: FileExistsError", report(result)["children"][0]["reason"])
        self.assertEqual(0, report(result)["children_run"])
        self.assertEqual({}, submitted(out_tar))

    def test_landing_replaces_a_link_in_the_workspace_and_never_writes_through_it(self) -> None:
        root = self.directory()
        outside, workspace, child_ws = root / "outside.c", root / "ws", root / "child"
        outside.write_text("UNTOUCHED\n", encoding="utf-8")
        (workspace / "src").mkdir(parents=True)
        os.symlink(outside, workspace / "src" / "a.c")
        (child_ws / "src").mkdir(parents=True)
        (child_ws / "src" / "a.c").write_text("LANDED\n", encoding="utf-8")
        delegation.land(child_ws, workspace, {"src/a.c": "sha256:x"})
        self.assertEqual("UNTOUCHED\n", outside.read_text(encoding="utf-8"))
        self.assertFalse((workspace / "src" / "a.c").is_symlink())
        self.assertEqual("LANDED\n", (workspace / "src" / "a.c").read_text(encoding="utf-8"))

    def test_landing_refuses_a_path_under_a_linked_directory(self) -> None:
        root = self.directory()
        (root / "elsewhere").mkdir()
        (root / "ws").mkdir()
        os.symlink(root / "elsewhere", root / "ws" / "src")
        (root / "child" / "src").mkdir(parents=True)
        (root / "child" / "src" / "a.c").write_text("x", encoding="utf-8")
        with self.assertRaises(delegation.NotARegularFile):
            delegation.land(root / "child", root / "ws", {"src/a.c": "sha256:x"})
        self.assertEqual([], list((root / "elsewhere").iterdir()))

    def test_landing_a_file_where_an_empty_directory_was(self) -> None:
        root = self.directory()
        (root / "ws" / "out").mkdir(parents=True)
        (root / "child").mkdir()
        (root / "child" / "out").write_text("file now", encoding="utf-8")
        os.chmod(root / "child" / "out", 0o755)
        delegation.land(root / "child", root / "ws", {"out": "sha256:x"})
        self.assertEqual("file now", (root / "ws" / "out").read_text(encoding="utf-8"))
        self.assertEqual(0o755, (root / "ws" / "out").stat().st_mode & 0o777)


class ReviewFixScenarioTests(TempDirCase):
    """End-to-end cases the review asked for: relative run directories, build output, real-thread failures."""

    def test_a_relative_lanes_directory_still_gives_each_child_an_absolute_workspace(self) -> None:
        agent = PlanningAgent()
        root = self.directory()
        (root / "workspace").mkdir()
        subprocess.run(["git", "init", "--quiet", str(root / "workspace")], check=True)
        previous = os.getcwd()
        os.chdir(root)
        self.addCleanup(os.chdir, previous)
        ctx = ExecutionContext(
            repo_root=REPO_ROOT,
            task=TASK,
            workspace=root / "workspace",
            control_dir=root / "control",
            command_template=_default_command_template(REPO_ROOT),
            env={},
            timeout_seconds=1800,
            runner=agent,
            lanes_dir=Path("relative-lanes"),
        )
        result = delegation.DelegationStrategy("G", parallel=False, executor=in_order).execute(ctx)
        workspace = agent.session("child-a")["workspace"]
        self.assertTrue(workspace.is_absolute())
        self.assertEqual((root / "relative-lanes" / "a" / "workspace").resolve(), workspace)
        self.assertEqual(delegation.DONE, (result.delegation or {})["outcome"])

    def test_the_adapter_resolves_the_lanes_directory_of_a_relative_run_directory(self) -> None:
        agent = PlanningAgent()
        root = self.directory()
        previous = os.getcwd()
        os.chdir(root)
        self.addCleanup(os.chdir, previous)
        strategy = delegation.DelegationStrategy("G", parallel=False, executor=in_order)
        adapter = SupervisorAgentAdapter(repo_root=REPO_ROOT, runner=agent, strategy=strategy)
        with temporary_files_in(root):
            adapter.produce_submission(TASK, Path("out") / "G" / "r1" / "inst" / "submission.tar.gz")
        self.assertEqual(
            (root / "out" / "G" / "r1" / "inst" / LANES_DIR / "a" / "workspace").resolve(), agent.session("child-a")["workspace"]
        )

    def test_build_output_the_workspace_ignores_neither_counts_nor_lands(self) -> None:
        plan = {"children": [child("a", ["src/a/", ".gitignore"], files=2)]}
        files = {"a": {".gitignore": "build/\n", "src/a/a.c": "A\n", "build/a.o": "OBJ\n", "build/b.o": "OBJ\n"}}
        result, out_tar = run_delegation("G", PlanningAgent(plan, child_files=files))
        self.assertEqual(delegation.DONE, report(result)["outcome"])
        self.assertEqual({".gitignore": "build/\n", "src/a/a.c": "A\n"}, submitted(out_tar))
        self.assertEqual(2, report(result)["children"][0]["files_changed"])

    def test_unignored_build_output_outside_the_childs_paths_fails_it(self) -> None:
        files = {"a": {"src/a/a.c": "A\n", "build/a.o": "OBJ\n"}, "b": {}}
        result, _ = run_delegation("G", PlanningAgent(child_files=files))
        self.assertEqual(
            (delegation.CHILD_FAILED, delegation.OUT_OF_SCOPE), (report(result)["outcome"], report(result)["reason"])
        )
        self.assertEqual("a", report(result)["failed_child"])

    def test_a_child_that_leaves_a_hard_link_is_refused(self) -> None:
        def hard_link(child_id: str, workspace: Path) -> None:
            (workspace / "src" / "a").mkdir(parents=True)
            (workspace / "src" / "a" / "one.c").write_text("x", encoding="utf-8")
            os.link(workspace / "src" / "a" / "one.c", workspace / "src" / "a" / "two.c")

        result, out_tar = run_delegation("G", PlanningAgent(during=hard_link))
        self.assertEqual(delegation.REFUSED_ENTRY, report(result)["reason"])
        self.assertEqual(TREATMENT_VALID, result.strategy.treatment_validity)
        self.assertEqual({}, submitted(out_tar))

    def test_a_failure_while_a_sibling_runs_on_a_real_thread_still_lands_the_sibling(self) -> None:
        met = threading.Barrier(2, timeout=30)

        def together(child_id: str, workspace: Path) -> None:
            met.wait()  # both children are in flight before either ends

        agent = PlanningAgent(returncodes={"child-a": 124}, during=together)
        result, out_tar = run_delegation("F", agent, executor=delegation._threads)
        self.assertEqual(2, agent.most_in_flight)
        self.assertEqual({"src/b/b.c": "int b;\n"}, submitted(out_tar))
        self.assertEqual(
            (delegation.CHILD_FAILED, "agent_timeout", "a"),
            tuple(report(result)[k] for k in ("outcome", "reason", "failed_child")),
        )
        self.assertEqual({"a": "failed", "b": "done"}, {c["child_id"]: c["verdict"] for c in report(result)["children"]})

    def test_no_child_of_a_batch_starts_after_one_of_it_failed(self) -> None:
        agent = PlanningAgent()
        result, _ = run_delegation("F", agent, before=lambda cell: (cell / LANES_DIR / "a").mkdir(parents=True))
        self.assertEqual(["plan"], agent.phases())
        self.assertEqual(["a"], [c["child_id"] for c in report(result)["children"]])
        self.assertEqual(TREATMENT_INVALID, result.strategy.treatment_validity)
        self.assertEqual(delegation.HARNESS_ERROR, result.strategy.to_dict()["treatment_invalid_reason"])

    def test_a_runner_that_raises_takes_the_cell_out_of_the_comparison(self) -> None:
        def explode(child_id: str, workspace: Path) -> None:
            raise RuntimeError("runner broke")

        result, _ = run_delegation("G", PlanningAgent(during=explode))
        self.assertEqual(TREATMENT_INVALID, result.strategy.treatment_validity)

    def test_a_cleanroom_cell_is_left_out_of_the_plan_valid_rate(self) -> None:
        def record(outcome: str, valid: bool) -> dict[str, Any]:
            return {"outcome": outcome, "plan_valid": valid}

        summary = lanes_module.summarize_delegation(
            [
                record(delegation.DONE, True),
                record(delegation.PLAN_INVALID, False),
                record(delegation.CLEANROOM_UNSUPPORTED, False),
            ]
        )
        self.assertEqual((3, 1, 0.5), (summary["cells"], summary["plans_valid"], summary["plan_valid_rate"]))
        self.assertEqual(0, summary["children_planned"])
        self.assertIsNone(lanes_module.summarize_delegation([record(delegation.CLEANROOM_UNSUPPORTED, False)])["plan_valid_rate"])


class CleanroomTests(TempDirCase):
    """A cleanroom cell end to end is in test_benchmark_delegation_cleanroom; this is what the lane itself sees."""

    def cleanroom_context(self, agent: PlanningAgent) -> ExecutionContext:
        root = self.directory()
        (root / "workspace").mkdir()
        return ExecutionContext(
            repo_root=REPO_ROOT,
            task=TASK,
            workspace=root / "workspace",
            control_dir=root / "control",
            command_template=_default_command_template(REPO_ROOT),
            env={},
            timeout_seconds=1800,
            runner=agent,
            agent_workspace=agent_workspace_for(cleanroom=True),
        )

    def test_in_a_cleanroom_the_planner_s_handoff_is_read_from_the_workspace_never_the_host(self) -> None:
        # The agent's tools reach only /workspace: a handoff at the host's control path is one the
        # agent couldn't have written there, so it is never read as the plan.
        agent = PlanningAgent()
        result = build_strategy("F").execute(self.cleanroom_context(agent))
        self.assertEqual(["plan"], agent.phases())
        self.assertEqual(delegation.PLAN_INVALID, (result.delegation or {}).get("outcome"))
        self.assertIn("`/workspace/.rpi/plan-handoff.json`", agent.session("plan")["prompt"])

    def test_in_a_cleanroom_a_handoff_left_in_the_workspace_before_the_planner_is_not_its_plan(self) -> None:
        agent = PlanningAgent()
        ctx = self.cleanroom_context(agent)
        (ctx.workspace / ".rpi").mkdir()
        (ctx.workspace / ".rpi" / "plan-handoff.json").write_text(
            json.dumps({"status": "done", "lane_plan": TWO_INDEPENDENT}), encoding="utf-8"
        )
        result = build_strategy("G").execute(ctx)
        self.assertEqual(["plan"], agent.phases())
        self.assertEqual(delegation.PLAN_INVALID, (result.delegation or {}).get("outcome"))

    def test_in_a_cleanroom_the_harness_never_follows_a_link_to_read_or_remove_the_planner_s_handoff(self) -> None:
        # The planner's container writes .rpi/; a link there points wherever the agent liked on the host.
        plan = json.dumps({"status": "done", "lane_plan": TWO_INDEPENDENT})
        for linked in (".rpi", ".rpi/plan-handoff.json"):
            with self.subTest(linked=linked):
                ctx = self.cleanroom_context(PlanningAgent())
                outside = self.directory()
                (outside / "plan-handoff.json").write_text(plan, encoding="utf-8")
                if linked == ".rpi":
                    (ctx.workspace / ".rpi").symlink_to(outside, target_is_directory=True)
                else:
                    (ctx.workspace / ".rpi").mkdir()
                    (ctx.workspace / linked).symlink_to(outside / "plan-handoff.json")
                _, written = delegation.planner_handoff_paths(ctx)

                self.assertIsNone(delegation.collect_planner_handoff(ctx, written))
                self.assertEqual(plan, (outside / "plan-handoff.json").read_text(encoding="utf-8"))
                self.assertFalse((ctx.control_dir / "plan" / "handoff.json").exists())

    def test_in_a_cleanroom_the_planner_s_handoff_is_kept_as_evidence_and_removed_from_the_workspace(self) -> None:
        ctx = self.cleanroom_context(PlanningAgent())
        (ctx.workspace / ".rpi").mkdir()
        (ctx.workspace / ".rpi" / "plan-handoff.json").write_text(
            json.dumps({"status": "done", "lane_plan": CHAIN}), encoding="utf-8"
        )
        _, written = delegation.planner_handoff_paths(ctx)

        self.assertEqual({"status": "done", "lane_plan": CHAIN}, delegation.collect_planner_handoff(ctx, written))
        self.assertFalse(written.exists())
        self.assertEqual(CHAIN, json.loads((ctx.control_dir / "plan" / "handoff.json").read_text(encoding="utf-8"))["lane_plan"])

    def test_the_lanes_command_still_refuses_the_judge_with_cleanroom(self) -> None:
        parser = run_module.build_parser()
        args = parser.parse_args(["lanes", "--run-dir", "x", "--lanes", "F", "--cleanroom", "--judge", "--eval"])
        self.assertIn("--judge can't be used with --cleanroom yet", run_module.lanes_usage_error(args) or "")
        self.assertIsNone(run_module.lanes_usage_error(parser.parse_args(["lanes", "--run-dir", "x", "--lanes", "F", "G"])))
        self.assertIsNone(run_module.lanes_usage_error(parser.parse_args(["lanes", "--run-dir", "x", "--cleanroom"])))


class ChildEnvironmentTests(unittest.TestCase):
    def test_a_child_reports_into_its_own_directory_only_when_the_cell_asked_for_reports(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            root = Path(temp_dir) / "lanes" / "a"
            cell = {"HOME": "/h", SESSIONS_DIR_ENV: "/run/F/r1/inst/agent-sessions"}
            self.assertEqual(
                {"HOME": "/h", SESSIONS_DIR_ENV: str((root / "agent-sessions").resolve())},
                delegation.child_environment(cell, root),
            )
            self.assertEqual({"HOME": "/h"}, delegation.child_environment({"HOME": "/h"}, root))
            self.assertEqual("/run/F/r1/inst/agent-sessions", cell[SESSIONS_DIR_ENV], "the cell's own environment is left alone")

    def test_child_reports_directories_are_found_in_child_order_and_only_real_ones(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            cell = Path(temp_dir)
            self.assertEqual([], delegation.child_sessions_dirs(cell))
            for child in ("b", "a"):
                (cell / LANES_DIR / child / "agent-sessions").mkdir(parents=True)
            (cell / LANES_DIR / "c").mkdir()
            (cell / LANES_DIR / "d").mkdir()
            (cell / LANES_DIR / "d" / "agent-sessions").symlink_to(cell / LANES_DIR / "a" / "agent-sessions")
            self.assertEqual(
                [cell / LANES_DIR / "a" / "agent-sessions", cell / LANES_DIR / "b" / "agent-sessions"],
                delegation.child_sessions_dirs(cell),
            )


class OptInTests(unittest.TestCase):
    def test_the_default_matrix_is_still_a_to_e(self) -> None:
        self.assertEqual(("A", "B", "C", "D", "E"), ALL_LANES)
        self.assertEqual(("F", "G"), DELEGATION_LANES)
        args = run_module.build_parser().parse_args(["lanes", "--run-dir", "x"])
        self.assertEqual(["A", "B", "C", "D", "E"], args.lanes)

    def test_f_and_g_are_built_when_named(self) -> None:
        f, g = build_strategy("F"), build_strategy("G")
        assert isinstance(f, delegation.DelegationStrategy) and isinstance(g, delegation.DelegationStrategy)
        self.assertEqual(("F", True, "G", False), (f.name, f.parallel, g.name, g.parallel))

    def test_an_unknown_lane_names_every_known_one(self) -> None:
        with self.assertRaisesRegex(ValueError, r"expected one of A, B, C, D, E, F, G"):
            build_strategy("H")

    def test_a_strategy_result_without_delegation_records_none(self) -> None:
        self.assertNotIn("delegation", StrategyResult(lane="B", returncode=0).to_dict())
        self.assertEqual(
            {"outcome": "x"}, StrategyResult(lane="F", returncode=0, delegation={"outcome": "x"}).to_dict()["delegation"]
        )

    def test_the_benchmark_never_imports_the_live_lane_controller_or_its_run_state(self) -> None:
        # run_lanes, and what keeps a live run's state where operator status reads it: attempt records and
        # the run marker (lane_recovery), lane worktrees (lane_workspace), lane spans and gauges (lane_telemetry).
        live = ["run_lanes", "lane_recovery", "lane_workspace", "lane_telemetry"]
        probe = (
            "import sys, automation.benchmark.run, automation.benchmark.delegation, automation.benchmark.lanes; "
            f"print(sorted(m for m in {live!r} if 'automation.supervisor.' + m in sys.modules))"
        )
        output = subprocess.run([sys.executable, "-c", probe], cwd=REPO_ROOT, capture_output=True, text=True, check=True)
        self.assertEqual("[]", output.stdout.strip())


def _report(mean_pass: float) -> EffectivenessReport:
    return EffectivenessReport((InstanceScore("inst", 10, round(mean_pass * 10)),))


class ComparisonTests(TempDirCase):
    """F and G in the lane comparison: their own section, compared with B and with each other."""

    def cell(self, run_dir: Path, lane: str, record: Optional[dict[str, Any]], seconds: float) -> None:
        directory = Cell(lane, 1, TASK.instance_id).directory(run_dir)
        directory.mkdir(parents=True)
        strategy = {"lane": lane, "seconds": seconds, "agent_invocations": 1, "phase_failures": 0, "phases": []}
        if record is not None:
            strategy["delegation"] = record
        provenance = {"lane": lane, "returncode": 0, "strategy": strategy}
        (directory / lanes_module.PROVENANCE_FILENAME).write_text(json.dumps(provenance), encoding="utf-8")

    def delegation_record(self, lane: str, valid: bool, wall: float, session: float, held=()) -> dict[str, Any]:
        children = (delegation.ChildRecord("a", ("a/",), (), "done", budget_seconds=1000, seconds=session - 10, returncode=0),)
        plan = lane_plan.parse_plan(TWO_INDEPENDENT) if valid else None
        return delegation.delegation_report(
            lane=lane,
            slots=4 if lane == "F" else 1,
            delegation_settings=delegation.delegation_for(1800),
            wall_ceiling_seconds=1800,
            planning_budget_seconds=327,
            planning_seconds=10.0,
            plan_check=delegation.PlanCheck(plan if isinstance(plan, lane_plan.Plan) else None, () if valid else ("bad",)),
            raw_plan=None,
            children=children if valid else (),
            held_by_overlap=held,
            max_concurrent_children=2 if lane == "F" else 1,
            wall_seconds=wall,
            outcome=delegation.DONE if valid else delegation.PLAN_INVALID,
            reason="",
        )

    def test_a_lane_that_delegated_is_summarized_with_its_plan_rate_overlaps_and_true_wall_time(self) -> None:
        run_dir = self.directory()
        self.cell(run_dir, "F", self.delegation_record("F", True, wall=400, session=900, held=("b",)), seconds=900)
        summary = lanes_module.summarize_lane(run_dir, "F", 1, [_report(0.5)])
        self.assertEqual(
            {
                "cells": 1,
                "plans_valid": 1,
                "plan_valid_rate": 1.0,
                "outcomes": {"done": 1},
                "children_planned": 2,
                "children_run": 1,
                "children_done": 1,
                "children_held_by_overlap": 1,
                "overlap_hold_rate": 0.5,
                "max_concurrent_children": 2,
                "wall_seconds": 400.0,
                "mean_wall_seconds": 400.0,
                "session_seconds": 900.0,
                "wall_ceiling_seconds": 1800,
                "session_budget_seconds": 1327,
            },
            summary["delegation"],
        )
        self.assertEqual(900.0, summary["efficiency"]["wall_clock_seconds"])

    def test_plan_valid_rate_counts_invalid_plans_as_cells(self) -> None:
        records = [self.delegation_record("G", ok, wall=10, session=20) for ok in (True, False, False, True)]
        summary = lanes_module.summarize_delegation(records)
        self.assertEqual(
            (2, 0.5, {"done": 2, "lane_plan_invalid": 2}),
            (summary["plans_valid"], summary["plan_valid_rate"], summary["outcomes"]),
        )
        self.assertEqual(4, summary["children_planned"])
        self.assertIsNone(lanes_module.summarize_delegation([self.delegation_record("G", False, 1, 1)])["overlap_hold_rate"])

    def test_a_lane_without_delegation_has_no_delegation_summary(self) -> None:
        run_dir = self.directory()
        self.cell(run_dir, "B", None, seconds=700)
        self.assertNotIn("delegation", lanes_module.summarize_lane(run_dir, "B", 1, [_report(0.5)]))

    def summaries(self) -> list[dict[str, Any]]:
        run_dir = self.directory()
        self.cell(run_dir, "B", None, seconds=700)
        self.cell(run_dir, "F", self.delegation_record("F", True, wall=400, session=900), seconds=900)
        self.cell(run_dir, "G", self.delegation_record("G", True, wall=950, session=950), seconds=950)
        return [lanes_module.summarize_lane(run_dir, lane, 1, [_report(p)]) for lane, p in (("B", 0.4), ("F", 0.6), ("G", 0.5))]

    def test_f_and_g_are_compared_with_b_and_with_each_other_on_measured_wall_time_too(self) -> None:
        deltas = {delta["comparison"]: delta for delta in lanes_module.lane_deltas(self.summaries())}
        self.assertEqual(["F - B", "G - B", "F - G"], list(deltas))
        self.assertEqual(
            (0.2, 200.0, -300.0),
            tuple(deltas["F - B"][k] for k in ("mean_pass_fraction", "wall_clock_seconds", "true_wall_seconds")),
        )
        self.assertEqual(
            (0.1, 250.0, 250.0),
            tuple(deltas["G - B"][k] for k in ("mean_pass_fraction", "wall_clock_seconds", "true_wall_seconds")),
        )
        self.assertEqual(
            (0.1, -50.0, -550.0),
            tuple(deltas["F - G"][k] for k in ("mean_pass_fraction", "wall_clock_seconds", "true_wall_seconds")),
        )
        self.assertEqual("children in parallel rather than in series", deltas["F - G"]["treatment"])

    def test_adjacent_a_to_e_deltas_carry_no_true_wall_field(self) -> None:
        run_dir = self.directory()
        self.cell(run_dir, "A", None, seconds=600)
        self.cell(run_dir, "B", None, seconds=700)
        summaries = [lanes_module.summarize_lane(run_dir, lane, 1, [_report(0.4)]) for lane in "AB"]
        (delta,) = lanes_module.lane_deltas(summaries)
        self.assertEqual("B - A", delta["comparison"])
        self.assertNotIn("true_wall_seconds", delta)

    def test_the_markdown_has_a_delegation_section_only_when_f_or_g_ran(self) -> None:
        summaries = self.summaries()
        comparison = {"lanes": summaries, "deltas": lanes_module.lane_deltas(summaries), "note": "n"}
        markdown = lanes_module.render_comparison_markdown(comparison)
        self.assertIn("## Delegation (lanes F and G)", markdown)
        self.assertIn("| F | 1/1 | 100.0% | 2 | 1 | 1 | 0 | 2 | 400 | 900 | 1800 | 1327 |", markdown)
        self.assertIn("| F - G | -550 |", markdown)
        without = {"lanes": summaries[:1], "deltas": [], "note": "n"}
        self.assertNotIn("Delegation", lanes_module.render_comparison_markdown(without))

    def test_run_cell_records_the_delegation_in_run_json(self) -> None:
        run_dir = self.directory()
        strategy = delegation.DelegationStrategy("G", parallel=False, executor=in_order)
        adapter = SupervisorAgentAdapter(repo_root=REPO_ROOT, runner=PlanningAgent(), strategy=strategy)
        provenance = lanes_module.run_cell(Cell("G", 1, TASK.instance_id), run_dir, adapter, REPO_ROOT, repo_sha="sha")
        on_disk = json.loads((Cell("G", 1, TASK.instance_id).directory(run_dir) / lanes_module.PROVENANCE_FILENAME).read_text())
        self.assertEqual(provenance["strategy"]["delegation"], on_disk["strategy"]["delegation"])
        self.assertEqual(delegation.DONE, on_disk["strategy"]["delegation"]["outcome"])
        self.assertEqual(TREATMENT_VALID, on_disk["treatment_validity"])


if __name__ == "__main__":
    unittest.main()
