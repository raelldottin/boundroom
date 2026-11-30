"""Lanes F and G in ProgramBench's cleanroom: a witness for every session (RA-LANE-013).

The cell runs end to end through the real adapter, the real preflight, the real sandbox probe
and the real witnesses. Only Docker (``CleanroomDocker``, at ``_subprocess_docker``) and the
agent CLI (``CleanroomHermes``, at the runner seam) are stood in for: Hermes makes one container
per session, on the workspace that session was handed, and removes it when the session ends.
"""

from __future__ import annotations

import json
import re
import shlex
import tempfile
import threading
import unittest
import unittest.mock
from pathlib import Path
from typing import Mapping, Optional

from automation.benchmark import cleanroom, delegation, witness
from automation.benchmark import lanes as lanes_module
from automation.benchmark import run as run_module
from automation.benchmark.adapter import AGENT_SESSIONS_DIR, LANES_DIR, SupervisorAgentAdapter
from automation.benchmark.lanes import Cell
from automation.benchmark.strategies import workspace_instruction
from automation.benchmark.witness import SESSIONS_DIR_ENV, WITNESS_SUFFIX
from automation.tests.test_benchmark_adapter import CleanroomDocker
from automation.tests.test_benchmark_delegation import TWO_INDEPENDENT, PlanningAgent, report, submitted
from automation.tests.test_benchmark_lanes import REPO_ROOT, TASK, TempDirCase, temporary_files_in
from automation.tests.test_benchmark_witness import inspected

WAIT = 10
WORKSPACE_SENTENCE = workspace_instruction("/workspace")


class SessionDocker(CleanroomDocker):
    """The cleanroom's Docker, with containers that live as long as the session that made them.

    ``refuse_hand_back`` names a workspace whose hand-back (the witness's chown) fails.
    """

    def __init__(self, refuse_hand_back: Optional[Path] = None) -> None:
        super().__init__()
        self.drop_after_inspect = False
        self.refuse_hand_back = refuse_hand_back

    def _answer(self, argv: list[str]) -> tuple[int, str, str]:
        if argv[1] == "run" and self.refuse_hand_back is not None and f"{self.refuse_hand_back}:/workspace" in argv:
            self.calls.append(argv)
            return 125, "", "docker: Error response from daemon: no space left on device\n"
        return super()._answer(argv)

    def launch(self, workspace: Path, *task_ids: str, network_mode: str = "none") -> list[str]:
        made = []
        for task_id in task_ids:
            self.created += 1
            container = f"{self.created:064x}"
            self.inspect[container] = inspected(workspace, container=container, task_id=task_id, network_mode=network_mode)
            made.append(container)
        self.create(*made)
        return made

    def stop(self, containers: list[str]) -> None:
        for container in containers:
            self.remove(container)

    def inspections(self, container: str) -> int:
        return sum(1 for call in self.calls if call[1] == "inspect" and call[-1] == container)

    def until(self, condition, timeout: float = WAIT) -> bool:
        with self.called:
            return self.called.wait_for(condition, timeout=timeout)


class CleanroomHermes:
    """The agent CLI in a cleanroom cell, in front of ``PlanningAgent``.

    Each session announces itself with a controls report in the reports directory its environment
    names, as run_agent.sh does, then gets one container on the workspace it was handed. Children
    that run side by side meet first and hold until each one's container was inspected twice, so
    every witness has seen every sibling's container while that sibling ran. ``bridged`` names the
    phases whose container is on a bridge network.
    """

    def __init__(self, docker: SessionDocker, agent: PlanningAgent, *, side_by_side: int = 1, bridged: tuple[str, ...] = ()):
        self.docker, self.agent, self.bridged = docker, agent, bridged
        self.met = threading.Barrier(side_by_side, timeout=WAIT) if side_by_side > 1 else None
        self.containers: dict[str, list[str]] = {}
        self._lock = threading.Lock()
        self._launched = 0
        # Sessions in flight at once, counted over the whole session rather than the agent's short write.
        self._in_flight = 0
        self.most_in_flight = 0

    def __call__(self, command: str, workspace: Path, env: Mapping[str, str], timeout: int) -> int:
        if "--sandbox-probe" in command:
            made = self.docker.launch(workspace, "default", "probe-a1b2")
            self.docker.until(lambda: all(self.docker.inspections(c) for c in made))
            self.docker.stop(made)
            return 0
        argv = shlex.split(command)
        slice_id = dict(zip(argv, argv[1:]))["--slice-id"]
        phase = slice_id.split(":", 1)[1]
        with self._lock:
            self._launched += 1
            stem = f"20261130T1200{self._launched:02d}Z-{4000 + self._launched}"
            self._in_flight += 1
            self.most_in_flight = max(self.most_in_flight, self._in_flight)
        try:
            return self._session(command, workspace, env, timeout, slice_id, phase, stem)
        finally:
            with self._lock:
                self._in_flight -= 1

    def _session(
        self, command: str, workspace: Path, env: Mapping[str, str], timeout: int, slice_id: str, phase: str, stem: str
    ) -> int:
        reports = Path(env[SESSIONS_DIR_ENV])
        reports.mkdir(parents=True, exist_ok=True)
        (reports / f"{stem}.controls.json").write_text(
            json.dumps({"slice_id": slice_id, "transport": "oneshot"}), encoding="utf-8"
        )
        children = phase.startswith(delegation.CHILD_PHASE_PREFIX)
        if children and self.met is not None:
            self.met.wait()
        made = self.docker.launch(workspace, "default", network_mode="bridge" if phase in self.bridged else "none")
        with self._lock:
            self.containers[phase] = made
        if children and self.met is not None:
            self.docker.until(lambda: self._all_seen_twice())
        else:
            self.docker.until(lambda: all(self.docker.inspections(c) for c in made))
        try:
            seen_command, reached = self._in_the_container(command, workspace)
            return self.agent(seen_command, reached, env, timeout)
        finally:
            self.docker.stop(made)

    def _in_the_container(self, command: str, workspace: Path) -> tuple[str, Path]:
        """What the agent's tools reach from inside its container: the workspace at /workspace, nothing of the host.

        A handoff path the prompt names under /workspace is the workspace's; any other, such as one in
        the host's control directory, is in the container's own layer and dies with it. Without lane
        B's workspace sentence, the agent's relative writes land in that layer too (run 37440878348).
        """
        argv = shlex.split(command)
        prompt = Path(argv[argv.index("--prompt-file") + 1]).read_text(encoding="utf-8")
        layer = Path(tempfile.mkdtemp(prefix="container-layer-"))
        told = re.search(r"(/workspace/\S+?handoff\S*?\.json)", prompt)
        handoff = workspace / told.group(1)[len("/workspace/") :] if told else layer / "handoff.json"
        handoff.parent.mkdir(parents=True, exist_ok=True)
        argv[argv.index("--handoff-file") + 1] = str(handoff)
        return shlex.join(argv), workspace if WORKSPACE_SENTENCE in prompt else layer

    def _all_seen_twice(self) -> bool:
        with self._lock:
            made = [c for phase, cs in self.containers.items() if phase != delegation.PLANNING_PHASE for c in cs]
        return len(made) >= 2 and all(self.docker.inspections(c) >= 2 for c in made)


def run_cleanroom_cell(lane: str, hermes: CleanroomHermes, docker: SessionDocker, cell_dir: Path):
    """One cleanroom cell of lane F or G through the real adapter; returns the adapter's result."""
    strategy = delegation.DelegationStrategy(lane, parallel=(lane == "F"))
    adapter = SupervisorAgentAdapter(repo_root=REPO_ROOT, runner=hermes, strategy=strategy, cleanroom=True)
    with (
        unittest.mock.patch.object(cleanroom, "_subprocess_docker", docker),
        unittest.mock.patch.object(witness, "_subprocess_docker", docker),
        temporary_files_in(cell_dir.parents[2]),
    ):
        return adapter.produce_submission(TASK, cell_dir / "submission.tar.gz")


def receipt_in(directory: Path) -> dict:
    """The one session receipt in a reports directory (the sandbox probe's is named for the probe)."""
    receipts = sorted(p for p in directory.glob(f"*{WITNESS_SUFFIX}") if not p.name.startswith("sandbox-probe"))
    assert len(receipts) == 1, f"expected one session receipt in {directory}, found {receipts}"
    return json.loads(receipts[0].read_text(encoding="utf-8"))


def container_ids(receipt: dict) -> list[str]:
    return [record["container_id"] for record in receipt["containers"]]


class CleanroomCellTests(TempDirCase):
    def test_a_cleanroom_cell_of_f_or_g_runs_every_session_under_a_witness_of_its_own(self) -> None:
        for lane, at_once in (("F", 2), ("G", 1)):
            with self.subTest(lane=lane):
                docker, agent = SessionDocker(), PlanningAgent(TWO_INDEPENDENT)
                hermes = CleanroomHermes(docker, agent, side_by_side=at_once)
                cell_dir = self.directory() / lane / "r1" / TASK.instance_id

                result = run_cleanroom_cell(lane, hermes, docker, cell_dir)

                self.assertEqual(["plan", "child-a", "child-b"], sorted(agent.phases(), key=["plan", "child-a", "child-b"].index))
                self.assertEqual(delegation.DONE, report(result)["outcome"])
                self.assertEqual(at_once, hermes.most_in_flight)
                self.assertEqual(
                    {"src/a/a.c": "int a;\n", "src/b/b.c": "int b;\n"},
                    {name: text for name, text in submitted(cell_dir / "submission.tar.gz").items() if name.startswith("src/")},
                )
                lanes_root = (cell_dir / LANES_DIR).resolve()
                # Each session's receipt sits beside its own controls report and holds its own container only.
                expected = {
                    cell_dir / AGENT_SESSIONS_DIR: hermes.containers["plan"],
                    lanes_root / "a" / AGENT_SESSIONS_DIR: hermes.containers["child-a"],
                    lanes_root / "b" / AGENT_SESSIONS_DIR: hermes.containers["child-b"],
                }
                for directory, containers in expected.items():
                    receipt = receipt_in(directory)
                    self.assertEqual(containers, container_ids(receipt), directory)
                    self.assertTrue(receipt["default_backend_verified"], directory)
                    self.assertTrue(receipt["default_backend_removed_after_exit"], directory)
                # Each child's workspace was handed back by its own witness before it was judged.
                handed_back = {call[call.index("-v") + 1] for call in docker.calls if call[1] == "run"}
                for child in ("a", "b"):
                    self.assertIn(f"{lanes_root / child / 'workspace'}:/workspace", handed_back)

    def test_a_witness_violation_in_one_child_is_that_child_s_and_fails_the_cell(self) -> None:
        docker, agent = SessionDocker(), PlanningAgent(TWO_INDEPENDENT)
        hermes = CleanroomHermes(docker, agent, side_by_side=2, bridged=("child-b",))
        cell_dir = self.directory() / "F" / "r1" / TASK.instance_id

        with self.assertRaises(cleanroom.CleanroomError) as refusal:
            run_cleanroom_cell("F", hermes, docker, cell_dir)

        lanes_root = (cell_dir / LANES_DIR).resolve()
        message = str(refusal.exception)
        self.assertIn(
            f"the session in {lanes_root / 'b' / 'workspace'}: the agent's container is on NetworkMode='bridge', not 'none'",
            message,
        )
        self.assertNotIn(str(lanes_root / "a" / "workspace"), message)
        a_receipt, b_receipt = (
            receipt_in(lanes_root / "a" / AGENT_SESSIONS_DIR),
            receipt_in(lanes_root / "b" / AGENT_SESSIONS_DIR),
        )
        self.assertEqual(
            ([[]], hermes.containers["child-a"]), ([r["violations"] for r in a_receipt["containers"]], container_ids(a_receipt))
        )
        self.assertEqual(hermes.containers["child-b"], container_ids(b_receipt))
        self.assertFalse(b_receipt["default_backend_verified"])

    def test_a_child_whose_workspace_can_t_be_handed_back_fails_the_cell_as_in_lane_b(self) -> None:
        root = self.directory()
        cell_dir = root / "G" / "r1" / TASK.instance_id
        docker = SessionDocker(refuse_hand_back=(cell_dir / LANES_DIR / "b" / "workspace").resolve())
        hermes = CleanroomHermes(docker, PlanningAgent(TWO_INDEPENDENT))

        with self.assertRaises(cleanroom.CleanroomError) as refusal:
            run_cleanroom_cell("G", hermes, docker, cell_dir)

        self.assertIn("could not hand the workspace back to the harness (rc 125)", str(refusal.exception))

    def test_the_planner_is_told_a_handoff_path_its_container_reaches_and_the_harness_keeps_it(self) -> None:
        docker, agent = SessionDocker(), PlanningAgent(TWO_INDEPENDENT)
        cell_dir = self.directory() / "F" / "r1" / TASK.instance_id

        result = run_cleanroom_cell("F", CleanroomHermes(docker, agent, side_by_side=2), docker, cell_dir)

        prompt = agent.session("plan")["prompt"]
        self.assertIn("`/workspace/.rpi/plan-handoff.json`", prompt)
        self.assertIn(WORKSPACE_SENTENCE, prompt)
        for child in ("child-a", "child-b"):
            self.assertIn(WORKSPACE_SENTENCE, agent.session(child)["prompt"])
        # Moved out of the workspace once read, so no child's copy holds the whole plan.
        self.assertFalse((result.workspace / ".rpi" / "plan-handoff.json").exists())
        kept = sorted(Path(result.workspace).parent.glob("pb-control-*/plan/handoff.json"))
        self.assertEqual(1, len(kept))
        self.assertEqual(TWO_INDEPENDENT, json.loads(kept[0].read_text(encoding="utf-8"))["lane_plan"])

    def test_the_lanes_command_takes_f_and_g_with_cleanroom(self) -> None:
        parser = run_module.build_parser()
        for lanes in (["F"], ["G"], ["B", "G", "F"]):
            with self.subTest(lanes=lanes):
                args = parser.parse_args(["lanes", "--run-dir", "x", "--lanes", *lanes, "--cleanroom"])
                self.assertIsNone(run_module.lanes_usage_error(args))


class ChildSessionReportsTests(TempDirCase):
    """Each child's session reports in its own directory, and in the cell's record (no Docker)."""

    def run_cell(self, lane: str, hermes) -> tuple[dict, Path]:
        run_dir = self.directory()
        strategy = delegation.DelegationStrategy(lane, parallel=(lane == "F"))
        adapter = SupervisorAgentAdapter(repo_root=REPO_ROOT, runner=hermes, strategy=strategy)
        cell = Cell(lane, 1, TASK.instance_id)
        with temporary_files_in(run_dir):
            record = lanes_module.run_cell(cell, run_dir, adapter, REPO_ROOT, repo_sha="0" * 40, environ={})
        return record, cell.directory(run_dir)

    def test_each_child_s_reports_are_its_own_and_reach_the_cell_s_record(self) -> None:
        agent = PlanningAgent(TWO_INDEPENDENT)
        record, cell_dir = self.run_cell("F", ReportingAgent(agent))

        self.assertEqual(delegation.DONE, record["strategy"]["delegation"]["outcome"])
        stems = {session["session"]: session["controls"]["slice_id"].split(":", 1)[1] for session in record["agent_sessions"]}
        self.assertEqual({"plan", "child-a", "child-b"}, set(stems.values()))
        by_phase = {phase: name for name, phase in stems.items()}
        self.assertNotIn("/", by_phase["plan"])
        for child in ("a", "b"):
            self.assertTrue(by_phase[f"child-{child}"].startswith(f"{LANES_DIR}/{child}/{AGENT_SESSIONS_DIR}/"))
            # Landed, so its workspace is gone; its reports are evidence and stay.
            self.assertFalse((cell_dir / LANES_DIR / child / "workspace").exists())
            self.assertEqual(1, len(list((cell_dir / LANES_DIR / child / AGENT_SESSIONS_DIR).glob("*.controls.json"))))
        self.assertEqual(1, len(list((cell_dir / AGENT_SESSIONS_DIR).glob("*.controls.json"))))
        self.assertEqual(["child-a", "child-b", "plan"], sorted(diagnosis["phase"] for diagnosis in record["session_diagnoses"]))
        # Named as in agent_sessions, so the two lists join on the session's name.
        self.assertEqual(stems, {diagnosis["session"]: diagnosis["phase"] for diagnosis in record["session_diagnoses"]})


class ReportingAgent:
    """``PlanningAgent``, announcing each session with a controls report where its environment says."""

    def __init__(self, agent: PlanningAgent) -> None:
        self.agent = agent
        self._lock = threading.Lock()
        self._launched = 0

    def __call__(self, command: str, workspace: Path, env: Mapping[str, str], timeout: int) -> int:
        argv = shlex.split(command)
        slice_id: Optional[str] = dict(zip(argv, argv[1:])).get("--slice-id")
        with self._lock:
            self._launched += 1
            stem = f"20261130T1300{self._launched:02d}Z-{5000 + self._launched}"
        reports = Path(env[SESSIONS_DIR_ENV])
        reports.mkdir(parents=True, exist_ok=True)
        (reports / f"{stem}.controls.json").write_text(
            json.dumps({"slice_id": slice_id, "transport": "oneshot"}), encoding="utf-8"
        )
        return self.agent(command, workspace, env, timeout)


if __name__ == "__main__":
    unittest.main()
