"""A witness per agent session, for lanes whose sessions run side by side (RA-LANE-013).

Lane F runs up to four child sessions at once, each in its own workspace, and every one of
them lists the same Docker daemon. These tests drive ``SessionWitnesses`` against a stand-in
for Docker, on real threads, and check what each session's witness concludes: its own
containers and only those, a sibling's never counted for or against it, and a violation
named for the session whose container it is.
"""

from __future__ import annotations

import json
import tempfile
import threading
import unittest
from pathlib import Path
from typing import Callable, Optional

from automation.benchmark.witness import SESSIONS_DIR_ENV, WITNESS_SUFFIX, SessionWitnesses
from automation.tests.test_benchmark_witness import IMAGE, IMAGE_ID, FakeDocker, inspected

WAIT = 10


class SessionWitnessesTests(unittest.TestCase):
    def setUp(self) -> None:
        temp_dir = tempfile.TemporaryDirectory()
        self.addCleanup(temp_dir.cleanup)
        self.root = Path(temp_dir.name)
        self.docker = FakeDocker(containers=[], inspect={})
        self.witnesses = SessionWitnesses(self.root / "agent-sessions", IMAGE, IMAGE_ID, run=self.docker, poll_seconds=0.01)
        self.runner = self.witnesses.wrap(self._session)
        self._numbered = 0

    # -- the stand-ins -----------------------------------------------------------------------

    def lane(self, name: str) -> tuple[Path, dict[str, str]]:
        """A session's own workspace and the environment that names its own reports directory."""
        workspace = self.root / "lanes" / name / "workspace"
        workspace.mkdir(parents=True)
        return workspace, {SESSIONS_DIR_ENV: str(self.root / "lanes" / name / "agent-sessions")}

    def container(self, workspace: Optional[Path], *, network_mode: str = "none") -> str:
        """A container Docker will answer for; ``workspace`` None mounts nothing at /workspace."""
        self._numbered += 1
        container = f"{self._numbered:064x}"
        raw = inspected(workspace or self.root, container=container, network_mode=network_mode)
        if workspace is None:
            raw["mounts"] = []
        self.docker.inspect[container] = raw
        return container

    def inspections(self, container: str) -> int:
        return sum(1 for call in self.docker.calls if call[1] == "inspect" and call[-1] == container)

    def wait_for(self, condition: Callable[[], bool]) -> None:
        with self.docker.called:
            self.assertTrue(self.docker.called.wait_for(condition, timeout=WAIT), "the witnesses never got there")

    def _session(self, command: str, workspace: Path, env, timeout: int) -> int:
        """Hermes: the containers ``command`` names appear partway in, between the test's two steps."""
        before, after = env.get("TEST_BEFORE"), env.get("TEST_STEP")
        if before is not None:
            before()
        self.docker.create(*[name for name in command.split()[1:] if name])
        if after is not None:
            after()
        return 0

    def session(
        self,
        workspace: Path,
        env: dict,
        *containers: str,
        step: Optional[Callable[[], object]] = None,
        before: Optional[Callable[[], object]] = None,
    ) -> int:
        steps = {key: value for key, value in (("TEST_BEFORE", before), ("TEST_STEP", step)) if value is not None}
        return self.runner(" ".join(("hermes", *containers)), workspace, {**env, **steps}, 300)

    def side_by_side(self, *sessions: tuple[Path, dict, tuple[str, ...]]) -> None:
        """Run the sessions on threads, each holding until every session's containers were inspected twice.

        They meet before any of them creates a container, so every witness has listed the daemon
        already and each container is new to all of them. Twice: once by the witness of the session
        that made it and once by each other one, so every witness has seen every sibling's
        container while the sibling still ran.
        """
        everything = [container for _, _, containers in sessions for container in containers]
        met = threading.Barrier(len(sessions), timeout=WAIT)

        def hold() -> None:
            self.wait_for(lambda: all(self.inspections(c) >= len(sessions) for c in everything))

        errors: list[BaseException] = []

        def go(workspace: Path, env: dict, containers: tuple[str, ...]) -> None:
            try:
                self.session(workspace, env, *containers, step=hold, before=met.wait)
            except BaseException as error:  # noqa: BLE001 - reported on the test's thread
                errors.append(error)

        threads = [threading.Thread(target=go, args=session) for session in sessions]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join(WAIT * 2)
        self.assertEqual([], errors)

    def receipt(self, env: dict) -> dict:
        receipts = sorted(Path(env[SESSIONS_DIR_ENV]).glob(f"*{WITNESS_SUFFIX}"))
        self.assertEqual(1, len(receipts), f"expected one witness receipt, found {receipts}")
        return json.loads(receipts[0].read_text(encoding="utf-8"))

    @staticmethod
    def ids(receipt: dict) -> list[str]:
        return [record["container_id"] for record in receipt["containers"]]

    # -- the behaviours ----------------------------------------------------------------------

    def test_sessions_side_by_side_each_record_their_own_container_and_never_a_sibling_s(self) -> None:
        (a, a_env), (b, b_env) = self.lane("a"), self.lane("b")
        mine_a, mine_b = self.container(a), self.container(b)

        self.side_by_side((a, a_env, (mine_a,)), (b, b_env, (mine_b,)))

        self.assertEqual([], self.witnesses.violations)
        self.assertEqual(([mine_a], [mine_b]), (self.ids(self.receipt(a_env)), self.ids(self.receipt(b_env))))
        for env in (a_env, b_env):
            self.assertTrue(self.receipt(env)["default_backend_verified"])
            self.assertEqual([], self.receipt(env)["existing_containers"])
        # Each session reaped and handed back only what was its own.
        removed = [call[-1] for call in self.docker.calls if call[1] == "rm"]
        self.assertEqual(sorted([mine_a, mine_b]), sorted(removed))
        handed_back = sorted(call[call.index("-v") + 1] for call in self.docker.calls if call[1] == "run")
        self.assertEqual(sorted([f"{a.resolve()}:/workspace", f"{b.resolve()}:/workspace"]), handed_back)

    def test_a_violation_is_named_for_the_session_whose_container_it_is_and_only_that_one(self) -> None:
        (a, a_env), (b, b_env) = self.lane("a"), self.lane("b")
        mine_a, bridged = self.container(a), self.container(b, network_mode="bridge")

        self.side_by_side((a, a_env, (mine_a,)), (b, b_env, (bridged,)))

        self.assertEqual(
            [f"the session in {b.resolve()}: the agent's container is on NetworkMode='bridge', not 'none'"],
            self.witnesses.violations,
        )
        self.assertEqual([[]], [record["violations"] for record in self.receipt(a_env)["containers"]])
        self.assertEqual(([mine_a], [bridged]), (self.ids(self.receipt(a_env)), self.ids(self.receipt(b_env))))

    def test_a_sibling_s_container_running_when_a_session_starts_is_not_reuse(self) -> None:
        (a, a_env), (b, b_env) = self.lane("a"), self.lane("b")
        mine_a = self.container(a)
        created, finished = threading.Event(), threading.Event()

        def a_holds() -> None:
            created.set()
            self.assertTrue(finished.wait(WAIT))

        a_thread = threading.Thread(target=self.session, args=(a, a_env, mine_a), kwargs={"step": a_holds})
        a_thread.start()
        try:
            self.assertTrue(created.wait(WAIT))
            # b makes no container of its own while a's is listed: a session that made none while
            # one of Hermes's was already present is the shape of reuse, unless that one is a sibling's.
            self.session(b, b_env)
        finally:
            finished.set()
            a_thread.join(WAIT)

        self.assertEqual([], self.witnesses.violations)
        self.assertEqual([], self.receipt(b_env)["existing_containers"])
        self.assertFalse(self.receipt(b_env)["observed"])

    def test_a_container_that_was_here_before_the_cell_still_counts_as_reuse(self) -> None:
        stranger = self.container(self.root / "elsewhere")
        self.docker.create(stranger)
        b, b_env = self.lane("b")

        self.session(b, b_env)

        self.assertEqual(
            [f"the session in {b.resolve()}: no container was created and 1 Hermes container(s) were already present"],
            self.witnesses.violations,
        )
        self.assertEqual([stranger], self.receipt(b_env)["existing_containers"])

    def test_a_container_on_a_finished_session_s_workspace_counts_against_the_session_that_sees_it(self) -> None:
        # The planning session ran in the cell's workspace and is over. A child whose container
        # mounts that workspace is not in its own: nobody else is running to own the container.
        (plan, plan_env), (a, a_env) = self.lane("plan"), self.lane("a")
        self.session(plan, plan_env, self.container(plan))
        wrong = self.container(plan)

        self.session(a, a_env, wrong)

        self.assertEqual(
            [
                f"the session in {a.resolve()}: /workspace comes from {str(plan)!r}, not this cell's workspace {str(a.resolve())!r}"
            ],
            self.witnesses.violations,
        )
        self.assertEqual([wrong], self.ids(self.receipt(a_env)))

    def test_a_container_that_mounts_no_session_s_workspace_is_recorded_once_and_fails_the_cell(self) -> None:
        (a, a_env), (b, b_env) = self.lane("a"), self.lane("b")
        mine_a, mine_b, unmounted = self.container(a), self.container(b), self.container(None)

        self.side_by_side((a, a_env, (mine_a, unmounted)), (b, b_env, (mine_b,)))

        holders = [env for env in (a_env, b_env) if unmounted in self.ids(self.receipt(env))]
        self.assertEqual(1, len(holders), "an unattributable container is one session's, not every session's")
        self.assertEqual(1, len(self.witnesses.violations))
        self.assertIn("has nothing mounted at /workspace", self.witnesses.violations[0])

    def test_a_container_listed_at_the_start_that_won_t_answer_an_inspect_still_counts_as_reuse(self) -> None:
        # A busy daemon is no reason to excuse a container that is still there to be reused.
        stranger = self.container(self.root / "elsewhere")
        self.docker.create(stranger)
        self.docker.inspect_fails = (stranger,)
        b, b_env = self.lane("b")

        self.session(b, b_env)

        self.assertEqual(
            [f"the session in {b.resolve()}: no container was created and 1 Hermes container(s) were already present"],
            self.witnesses.violations,
        )

    def test_a_container_gone_before_its_inspect_at_the_start_is_not_reuse(self) -> None:
        stranger = self.container(self.root / "elsewhere")
        self.docker.create(stranger)
        self.docker.inspect_fails = (stranger,)
        original = self.docker._answer

        def gone_once_inspected(argv: list[str]) -> tuple[int, str, str]:
            answer = original(argv)
            if argv[1] == "inspect" and argv[-1] == stranger and stranger in self.docker.containers:
                self.docker.containers.remove(stranger)
            return answer

        self.docker._answer = gone_once_inspected  # type: ignore[method-assign]
        b, b_env = self.lane("b")

        self.session(b, b_env)

        self.assertEqual([], self.witnesses.violations)

    def test_containers_whose_inspect_names_no_id_are_each_judged_by_the_session_that_saw_them(self) -> None:
        # An inspect can answer with nothing (`{}`): the container is still the one the daemon listed.
        (a, a_env), (b, b_env) = self.lane("a"), self.lane("b")
        first, second = self.container(None), self.container(None)
        self.docker.inspect[first], self.docker.inspect[second] = {}, {}

        self.session(a, a_env, first)
        self.session(b, b_env, second)

        self.assertEqual(([None], [None]), (self.ids(self.receipt(a_env)), self.ids(self.receipt(b_env))))
        for workspace in (a, b):
            self.assertIn(
                f"the session in {workspace.resolve()}: the agent's container has nothing mounted at /workspace",
                self.witnesses.violations,
            )

    def test_each_session_writes_its_receipt_where_its_own_environment_says(self) -> None:
        (a, a_env) = self.lane("a")
        Path(a_env[SESSIONS_DIR_ENV]).mkdir(parents=True)
        (Path(a_env[SESSIONS_DIR_ENV]) / "20261130T101010Z-42.controls.json").write_text("{}", encoding="utf-8")
        default_dir = self.root / "agent-sessions"

        self.session(a, a_env, self.container(a))
        self.session(a, {}, self.container(a))

        self.assertTrue((Path(a_env[SESSIONS_DIR_ENV]) / f"20261130T101010Z-42{WITNESS_SUFFIX}").is_file())
        self.assertEqual([f"session-2{WITNESS_SUFFIX}"], sorted(p.name for p in default_dir.glob(f"*{WITNESS_SUFFIX}")))


if __name__ == "__main__":
    unittest.main()
