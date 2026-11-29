"""Run queued slices in supervised lanes (SPEC-014 RA-LANE-005, RA-LANE-006).

``run_lanes`` is ``run_next`` with each slice in its own Git worktree, and with several slices at
once when the queue allows it. ``run_next._run`` sets the run up and hands it to ``LaneRun``, the
lane controller. The controller admits slices and runs each in a ``Lane``, whose hooks put the
claimed slice in a worktree; each lane runs ``run_next``'s own steps for one slice
(``run_next.slice_steps``), so the claim, the judging and the reports are ``run_next``'s.

- **Before anything.** A run inside a supervised slice and a board are refused, the run lock is
  taken, and ``lane_recovery``'s start check refuses while a slice is ``in_progress`` or an attempt
  record is open or unreadable. A detached ``HEAD`` is refused: integration moves a branch. A queue
  whose ``max_lanes`` is above 1 must name its ``integration_validations``.
- **Admission.** ``lane_admission.admit`` picks the slices to start, each time a lane starts or
  ends, up to the ceiling, the slices admissible beside the running lanes, and what is left of the
  run's autonomous budget. With no lane running, its first slice is the one
  ``policy.select_next_slice`` returns, so with one lane the order is ``run_next``'s.
- **One process does the supervising.** Every lane's steps run in this process's main thread, one
  at a time; only waiting for a runner happens beside them, in a thread per runner. So queue writes,
  attempt records, Git and integration never race, and an interrupt lands where Python delivers it.
- **Before the claim.** A lane worktree kept from an earlier slice, or a repository worktree dirty
  outside the paths the supervisor owns, is refused. Then the attempt record is written.
- **After the claim.** ``lane_workspace`` makes the worktree at the integration head, and runs the
  queue's ``lane_setup`` commands in it. The runner runs there, in its own process group, with the
  prompt, profile and paths of that worktree. The slice is measured, replayed and judged there.
- **Integration**, one finished lane at a time, in the order they finish (SPEC-014 "Integration"):
  a verdict other than ``done`` isn't integrated; a lane that left anything uncommitted fails with
  ``lane_uncommitted_changes``; if the branch hasn't moved since the lane started it is
  fast-forwarded to the judged head; if this run's own last integration moved it, the judged head
  is merged with a merge commit the controller makes in a scratch worktree; anything else that
  moved it is refused. A conflict fails the slice with ``lane_integration_conflict``. The queue's
  ``lane_setup`` and ``integration_validations`` run in the scratch worktree at the merge commit,
  and a failure fails it with ``lane_integration_validation``. Only once they pass is the branch
  fast-forwarded to the merge commit, so a refused merge never touches it. The lane's own commits
  keep their SHAs. Then the queue records ``done``, the record is closed, the handoff is copied to
  where ``run_next`` leaves it, and the worktree and its branch are removed.
- **Stopping.** A lane that stops the run (failed, blocked, ``stop_for_review`` or refused) closes
  admission. Lanes already running finish, are judged, and a ``done`` one is still integrated
  (SPEC-014 decision 4, as proposed). A finished lane is judged against the queue with the lanes
  still running seen as not yet started, so their slices count as the queue's next ones.
- **Interrupts.** Ctrl-C, ``SIGTERM`` and ``SIGHUP`` stop every runner's process group, with one
  shared grace period, and record each lane's slice as failed (``lane_recovery``). A lane that was
  integrating stays ``in_progress`` for ``--reconcile``, and a merge it had begun is abandoned. An
  error inside the controller stops the running lanes the same way before it stops the run.
- ``--reconcile`` resolves what an interrupted run left, from the attempt records.

With a ceiling of one, the queue writes, decision reports and exit codes are ``run_next``'s, apart
from the fields that name the worktree (SPEC-014 invariant 6; ``test_run_lanes_parity.py``).
"""

from __future__ import annotations

import argparse
import contextvars
import json
import os
import queue
import secrets
import shutil
import subprocess
import sys
import threading
from dataclasses import dataclass
from datetime import datetime, timezone
from functools import partial
from pathlib import Path
from typing import Any, Callable, Collection, Mapping, Optional, Sequence

REPO_ROOT = Path(__file__).resolve().parents[2]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from automation.supervisor import (  # noqa: E402
    kanban_projection,
    lane_admission,
    lane_recovery,
    lane_workspace,
    policy,
    run_next,
    runner_profile,
    settings,
)

REFUSED = 2  # refused before claiming, or a claimed slice failed under the supervisor, as run_next
EX_USAGE = 64  # sysexits.h, as run_next
EX_CONFIG = 78  # sysexits.h, as run_next
INTERRUPTED = 130  # 128 + SIGINT, what a shell reports for Ctrl-C
LANE_REPORT_KEY = "lane"


def build_parser() -> argparse.ArgumentParser:
    """``run_next``'s command line, plus the lane flags. The settings registry lists every option (SPEC-008)."""
    parser = run_next.build_parser()
    parser.description = (
        "Run queued slices in supervised lanes, each in its own Git worktree, several at once when the queue's "
        "policy.max_lanes allows it (SPEC-014). Works with the JSON queue only."
    )
    parser.add_argument(
        "--max-lanes",
        type=int,
        help="Lower the queue's policy.max_lanes for this run; never raise it.",
    )
    parser.add_argument(
        "--reconcile",
        action="store_true",
        help="Resolve the slices an interrupted run left in_progress, from its lane attempt records, then stop. "
        "With --dry-run, print what it would record and change nothing.",
    )
    return parser


def parse_args(argv: Optional[Sequence[str]] = None) -> argparse.Namespace:
    return build_parser().parse_args(argv)


# ---------------------------------------------------------------------------------------------------
# Pure rules
# ---------------------------------------------------------------------------------------------------


@dataclass(frozen=True)
class Ceiling:
    """The most lanes this run runs at once."""

    lanes: int


@dataclass(frozen=True)
class CeilingRefusal:
    message: str
    exit_code: int


def resolve_ceiling(policy_max_lanes: Optional[int], requested: Optional[int]) -> Ceiling | CeilingRefusal:
    """The queue's ``max_lanes`` (1 when absent), lowered by ``--max-lanes``, never raised."""
    queue_ceiling = 1 if policy_max_lanes is None else policy_max_lanes
    if requested is not None and requested < 1:
        return CeilingRefusal(f"stop: --max-lanes must be at least 1, not {requested}.", EX_USAGE)
    if requested is not None and requested > queue_ceiling:
        return CeilingRefusal(
            f"stop: --max-lanes {requested} is above the queue's max_lanes of {queue_ceiling}. "
            "A flag may lower the ceiling, never raise it; raising it is a reviewed change to the queue.",
            EX_CONFIG,
        )
    return Ceiling(queue_ceiling if requested is None else requested)


def integration_refusal(policy_max_lanes: Optional[int], integration_validations: Sequence[str]) -> Optional[str]:
    """Refuse a queue that allows several lanes but names no validations to run at a merge commit (SPEC-014)."""
    if (policy_max_lanes or 1) <= 1 or integration_validations:
        return None
    return (
        f"stop: the queue's policy.max_lanes is {policy_max_lanes}, and its policy.integration_validations is empty. "
        "Two slices that pass alone can land broken together, so a queue that allows several lanes must name the "
        "validations to run at each merge commit, such as its test suite."
    )


def admit_step(queue_data: dict, include_blocked: bool, ceiling: int) -> run_next.NothingEligible | run_next.Selected:
    """The one slice a dry run packages: the first the admission rule would start, or what to print when none can."""
    admission = lane_admission.admit(queue_data, (), lane_admission.Limits(ceiling=ceiling, budget=1))
    if not admission.start:
        return run_next.nothing_eligible(queue_data, include_blocked)
    found = policy.find_slice(queue_data, admission.start[0])
    assert found is not None, admission.start[0]  # admit only starts slices the queue has
    return run_next.Selected(found)


def admission_lines(queue_data: dict, ceiling: int, budget: int) -> list[str]:
    """What a dry run says about admission: the slices it would start, those held and why, and the worst-case session time."""
    admission = lane_admission.admit(queue_data, (), lane_admission.Limits(ceiling=ceiling, budget=budget))
    lines = [f"lanes: ceiling {ceiling}; would start {', '.join(admission.start) or 'nothing'}"]
    for hold in admission.held:
        by = f" by {hold.held_by}" if hold.held_by else ""
        lines.append(f"lanes: held {hold.slice_id} ({hold.reason}{by})")
    worst = len(admission.start) * queue_data["policy"]["handoff_timeout_seconds"]
    lines.append(f"lanes: worst-case session time {worst}s")
    return lines


def lane_budget(limit: int, started: int) -> int:
    """How many more lanes the run may start: its autonomous limit counts every lane started."""
    return max(0, limit - started)


def run_exit_code(stops: Sequence[int]) -> int:
    """The run's exit code, from the codes of the lanes that stopped it in the order they ended: the first that isn't 0."""
    return next((code for code in stops if code != 0), 0)


def dirty_refusal(dirty_paths: Sequence[str], supervisor_owned_paths: Sequence[str]) -> Optional[str]:
    """Refuse a repository worktree dirty outside supervisor-owned paths: integration moves its branch (SPEC-014)."""
    unexpected = policy.out_of_scope_paths(list(dirty_paths), [], list(supervisor_owned_paths))
    if not unexpected:
        return None
    return (
        "stop: the repository's worktree has changes outside the supervisor's own paths, and integrating a lane "
        "moves its branch. Commit or stash them first:\n- " + "\n- ".join(unexpected)
    )


def kept_refusal(kept: Sequence[lane_workspace.LaneWorktree]) -> Optional[str]:
    """Refuse to start a lane while one kept from an earlier slice is there, for a person to recover."""
    if not kept:
        return None
    return (
        f"stop: a lane worktree is kept at {kept[0].path} (branch {kept[0].branch or 'none'}) from an earlier slice. "
        "Recover its work, then remove it with 'git worktree remove' and delete its branch."
    )


def new_attempt_id(timestamp_token: str, token: str) -> str:
    """An attempt id: the run's timestamp token and a random token, safe as a path and ref component."""
    return lane_workspace.check_component(f"{timestamp_token}-{token}", "attempt id")


def interrupted_exit_code(error: KeyboardInterrupt) -> int:
    """128 plus the signal's number, as a shell reports a process a signal stopped: 130 for Ctrl-C."""
    if isinstance(error, lane_recovery.Terminated):
        return 128 + error.signum
    return INTERRUPTED


@dataclass(frozen=True)
class FastForward:
    """The branch is where the lane started: move it to the judged head."""


@dataclass(frozen=True)
class MergeOnto:
    """The branch moved since the lane started: merge the judged head onto *head*, where it is now."""

    head: str


@dataclass(frozen=True)
class IntegrationRefused:
    problem: str


def plan_integration(
    *, integration_ref: str, branch: Optional[str], head: Optional[str], base_sha: str, integrated_head: Optional[str]
) -> FastForward | MergeOnto | IntegrationRefused:
    """How a ``done`` lane lands (SPEC-014 "Integration", steps 2 and 3).

    The branch is merged onto only where this run's own last integration left it, *integrated_head*.
    Any other move was made by something outside the supervisor, so it is refused, as RA-LANE-005
    refused every move. With one lane the run never moves the branch while a lane runs, so a run of
    one lane only ever fast-forwards.
    """
    if branch != integration_ref:
        return IntegrationRefused(f"the repository is no longer on {integration_ref}")
    if head == base_sha:
        return FastForward()
    if head is None:
        return IntegrationRefused(f"Git couldn't read where {integration_ref} is")
    if head != integrated_head:
        return IntegrationRefused(
            f"{integration_ref} moved from {base_sha} to {head} while the lane ran, by a commit this run didn't "
            "integrate, and the supervisor merges only onto its own integrations"
        )
    return MergeOnto(head)


def judging_view(queue_data: dict, other_lanes: Collection[str]) -> dict:
    """The queue a finished lane is judged against: as the lanes that ended left it, with those still running not yet started.

    The next slice a handoff recommends is checked against the queue's own next slice. A slice
    another lane is running would otherwise read as no longer queued, and a recommendation of it,
    the slice a person would expect next, would stop the run for review.
    """
    return {
        **queue_data,
        "slices": [
            record | {"status": "queued"} if record["slice_id"] in other_lanes else record for record in queue_data["slices"]
        ],
    }


def merge_worktree(lane_worktree: Path) -> Path:
    """Where a lane's merge commit is made and validated: a scratch worktree beside the lane's own."""
    return lane_worktree.with_name(f"{lane_worktree.name}.merge")


def interrupt_plan(
    records: Sequence[lane_recovery.AttemptRecord],
) -> tuple[list[lane_recovery.AttemptRecord], list[lane_recovery.AttemptRecord]]:
    """Which attempts in flight an interrupt records as failed, and which it leaves ``in_progress``.

    Once integration has started, the judged head may already be on the branch, and only reconcile
    can tell, so those are left for it. Every other attempt failed, whether or not its runner started.
    """
    return [record for record in records if record.integration is None], [
        record for record in records if record.integration is not None
    ]


def merge_message(slice_id: str, attempt_id: str) -> str:
    """The controller's merge commit message. It carries no trailer: the commit is the supervisor's own."""
    return f"Merge slice {slice_id} from lane {attempt_id}"


def supervisor_failure(slice_id: str, problem: str, worktree: Path) -> run_next.Failure:
    return run_next.Failure(
        f"Supervisor error integrating slice {slice_id}: {problem}. Its worktree is kept at {worktree}.",
        "supervisor_error",
        REFUSED,
    )


def merge_failure(
    slice_id: str, integration_ref: str, conflicted: Sequence[str], output: str, worktree: Path
) -> run_next.Failure:
    """A merge Git refused: a conflict when it left unmerged paths, a supervisor error otherwise."""
    if conflicted:
        return run_next.Failure(
            f"Merging slice {slice_id} onto {integration_ref} conflicts in: {', '.join(conflicted)}. Nothing was merged; "
            f"its worktree is kept at {worktree}.",
            "lane_integration_conflict",
            REFUSED,
        )
    return supervisor_failure(slice_id, f"git merge failed: {output.strip() or 'no output'}", worktree)


def validation_failure(
    slice_id: str, failed: lane_workspace.LaneSetupFailed, merge_sha: str, integration_ref: str, worktree: Path
) -> run_next.Failure:
    """An integration validation failed at the merge commit. The branch never moved, so the merge is undone."""
    detail = str(failed).removeprefix("lane setup command ")
    output = failed.output.strip()
    return run_next.Failure(
        f"Integration validation {detail} at merge commit {merge_sha} of slice {slice_id}. The merge was undone: "
        f"{integration_ref} doesn't contain it. Its worktree is kept at {worktree}."
        + (f"\nOutput, from the end:\n{output}" if output else ""),
        "lane_integration_validation",
        REFUSED,
    )


# ---------------------------------------------------------------------------------------------------
# The shell: the lane controller run_next's _run hands the run to, and the lanes it runs
# ---------------------------------------------------------------------------------------------------


def _now() -> datetime:
    return datetime.now(timezone.utc)


# What a runner's waiting thread hands back: its exit code, or what stopped the wait.
Finished = tuple["Lane", "int | BaseException"]


class LaneRun(run_next.Workspace):
    """The lane controller (SPEC-014): admits slices and runs each in a ``Lane``, up to the ceiling."""

    entry_point: settings.EntryPoint = "run_lanes"

    def __init__(
        self,
        repo_root: Path,
        environ: Mapping[str, str],
        *,
        queue_path: Path,
        lane_root: Path,
        integration_ref: str,
        ceiling: int,
    ) -> None:
        super().__init__(repo_root)
        self.environ = environ
        self.queue_path = queue_path
        self.lane_root = lane_root
        self.integration_ref = integration_ref
        self.ceiling = ceiling
        # The lanes in flight, in the order they started: from admission until their steps end.
        self.lanes: list[Lane] = []
        self.finished: queue.Queue[Finished] = queue.Queue()
        # Where this run's last integration left the branch: the one place a lane is merged onto.
        self.integrated_head: Optional[str] = None
        self.store = run_next.JsonQueue(queue_path, self.lane_slice_ids)

    def lane_slice_ids(self) -> frozenset[str]:
        """The slices of the lanes in flight, which the queue may hold ``in_progress`` beside each other."""
        return frozenset(lane.slice_id for lane in self.lanes)

    def lane_paths(self) -> frozenset[Path]:
        """The worktrees of the lanes in flight: these aren't kept from an earlier slice."""
        return frozenset(lane.workspace.path for lane in self.lanes if lane.workspace is not None)

    # --- the run -------------------------------------------------------------------------------------

    def supervise(self, run: run_next.Run) -> int:
        """Admit and run lanes until admission closes or nothing is left, then return the run's exit code."""
        if run.args.dry_run:
            return run_next.supervise_in_order(run, Lane(self))
        run.store = self.store
        try:
            return self._admit_and_run(run)
        except Exception:
            # An error in one lane's steps, or in the controller, mustn't leave the others unsupervised.
            stopped = self.running()
            lane_recovery.stop_lanes(stopped, lane_recovery.DEFAULT_STOP_GRACE_SECONDS)
            self.interrupted(stopped, cause="the supervisor failed")
            raise

    def _admit_and_run(self, run: run_next.Run) -> int:
        stops: list[int] = []
        started = 0
        while True:
            if not stops:
                queue_data = self.store.load()
                budget = lane_budget(run.limit, started)
                admission = lane_admission.admit(
                    queue_data,
                    [lane.claim for lane in self.lanes if lane.claim is not None],
                    lane_admission.Limits(ceiling=self.ceiling, budget=budget),
                )
                if not admission.start and not self.lanes:
                    if budget:
                        run.tracer.mark("boundroom.select", result="none eligible")
                        for line in run_next.nothing_eligible(queue_data, run.args.include_blocked).lines:
                            print(line)
                    return run_exit_code(stops)
                for number, slice_id in enumerate(admission.start):
                    started += 1
                    # Each lane claims from the queue as it is now, with the lanes before it claimed.
                    stop = self._start(run, slice_id, queue_data if number == 0 else self.store.load())
                    if stop is not None:
                        stops.append(stop)
                        break
            if not self.lanes:
                return run_exit_code(stops)
            lane, outcome = self.finished.get()
            assert lane.steps is not None  # a lane only waits once its steps have started
            send: Callable[[], run_next.Launch] = (
                partial(lane.steps.throw, outcome) if isinstance(outcome, BaseException) else partial(lane.steps.send, outcome)
            )
            stop = self._advance(lane, send)
            if stop is not None:
                stops.append(stop)

    def _start(self, run: run_next.Run, slice_id: str, queue_data: dict) -> Optional[int]:
        found = policy.find_slice(queue_data, slice_id)
        assert found is not None, slice_id  # admit only starts slices the queue has
        lane = Lane(self, found)
        self.lanes.append(lane)
        steps = run_next.slice_steps(run, lane, found, queue_data)
        lane.steps = steps
        return self._advance(lane, partial(next, steps))

    def _advance(self, lane: Lane, step: Callable[[], run_next.Launch]) -> Optional[int]:
        """Run the lane's steps until they wait on their runner or end. Returns the run's exit code if they stop it.

        Each lane's steps run in a context of their own, so a telemetry span one lane opens isn't
        the parent of another's.
        """
        try:
            request = lane.context.run(step)
        except StopIteration as ended:
            self.lanes.remove(lane)
            return ended.value
        lane.start_runner(request, self.finished)
        return None

    # --- interrupts ------------------------------------------------------------------------------

    def running(self) -> list[lane_recovery.RunningLane]:
        return [
            lane_recovery.RunningLane(lane.record, lane.process)
            for lane in self.lanes
            if lane.record is not None and lane.process is not None
        ]

    def interrupted(self, stopped: Sequence[lane_recovery.RunningLane], cause: str = "interrupted") -> None:
        """Record the slice of every attempt in flight as failed, whether or not its runner had started.

        Once a lane's integration has started, its judged head may already be on the branch, and
        only reconcile can tell. Its slice is then left ``in_progress`` with its record open, and a
        merge it had begun in its worktree is aborted.
        """
        in_flight = [(lane, lane._open_record()) for lane in self.lanes if lane.record is not None]
        try:
            self._record_stopped(in_flight, {item.record.attempt_id for item in stopped}, cause)
        finally:
            # Close each lane's steps where they wait, so their temporary files and the runner's
            # profile are cleaned up now, not whenever the garbage collector gets to them.
            for lane in self.lanes:
                if lane.steps is not None:
                    lane.context.run(lane.steps.close)

    def _record_stopped(
        self, in_flight: Sequence[tuple[Lane, lane_recovery.AttemptRecord]], runner_stopped: Collection[str], cause: str
    ) -> None:
        if not in_flight:
            print(f"stop: {cause} between slices; nothing was in flight.", file=sys.stderr)
            return
        to_fail, integrating = interrupt_plan([record for _, record in in_flight])
        for lane, record in in_flight:
            if record in integrating:
                lane.abort_merge()
                print(
                    f"stop: {cause} while integrating slice {record.slice_id}. It stays in_progress; "
                    f"{lane_recovery.RECONCILE_HINT}.",
                    file=sys.stderr,
                )
        if not to_fail:
            return
        lane_recovery.record_interrupted_attempts(self.queue_path, self.lane_root, to_fail, _now())
        queue_data = lane_recovery.load_queue(self.queue_path, self.lane_root)
        for record in to_fail:
            found = policy.find_slice(queue_data, record.slice_id)
            what = "its runner was stopped, " if record.attempt_id in runner_stopped else ""
            print(
                f"stop: {cause}. Slice {record.slice_id}: {what}the queue records "
                f"{found['status'] if found else 'nothing'}, and its worktree, if any, is kept.",
                file=sys.stderr,
            )


class Lane(run_next.Workspace):
    """One lane: one attempt at one slice, in its own worktree. ``run_next.slice_steps`` calls the hooks."""

    entry_point: settings.EntryPoint = "run_lanes"

    def __init__(self, controller: LaneRun, slice_record: Optional[dict] = None) -> None:
        super().__init__(controller.repo_root)
        self.controller = controller
        self.environ = controller.environ
        self.lane_root = controller.lane_root
        self.slice_id = "" if slice_record is None else slice_record["slice_id"]
        self.claim = None if slice_record is None else lane_admission.Lane.for_slice(slice_record)
        self.context = contextvars.copy_context()
        self.steps: Optional[run_next.SliceSteps] = None
        self.attempt_id = ""
        self.queue_policy: dict = {}
        self.record: Optional[lane_recovery.AttemptRecord] = None
        self.workspace: Optional[lane_workspace.LaneWorkspace] = None
        self.process: Optional[subprocess.Popen[Any]] = None
        self.lane_report: Optional[dict] = None
        self.merge_commit: Optional[str] = None

    # --- before the claim ----------------------------------------------------------------------

    def select(self, queue_data: dict, include_blocked: bool) -> run_next.NothingEligible | run_next.Selected:
        """A dry run's slice. A real run's slices are the controller's to admit."""
        return admit_step(queue_data, include_blocked, self.controller.ceiling)

    def refusal(self, slice_record: dict, dirty_paths_before_run: list[str], queue_policy: dict) -> Optional[str]:
        kept = lane_workspace.kept_lanes(self.repo_root, self.environ, self.controller.lane_paths())
        return kept_refusal(kept) or dirty_refusal(dirty_paths_before_run, queue_policy["supervisor_owned_paths"])

    def root(self, slice_record: dict, timestamp_token: str) -> Path:
        self.attempt_id = new_attempt_id(timestamp_token, secrets.token_hex(4))
        self.proof_root = self.lane_root / self.attempt_id
        return self.proof_root

    def before_claim(self, slice_record: dict, base_sha: str, run_id: str) -> None:
        record = lane_recovery.new_attempt(
            slice_id=slice_record["slice_id"],
            attempt_id=self.attempt_id,
            run_id=run_id,
            base_sha=base_sha,
            lane_root=self.lane_root,
            integration_ref=self.controller.integration_ref,
            now=_now(),
        )
        lane_recovery.write_record(self.lane_root, record, new=True)
        self.record = record

    def unclaimed(self, slice_record: dict) -> None:
        """The claim's queue write failed and the slice is still queued: close the record written for it."""
        if self.record is not None:
            self._write(lane_recovery.closed(self.record, "queued", "The claim failed; the slice stayed queued.", _now()))
        self._finish(kept=True)

    # --- after the claim -----------------------------------------------------------------------

    def prepare(self, queue_policy: dict, handoff_path: Path, dirty_paths_before_run: list[str]) -> list[str]:
        record = self._open_record()
        self.queue_policy = queue_policy
        self.workspace = lane_workspace.create(
            self.repo_root, record.slice_id, record.attempt_id, record.base_sha, self.environ, self.controller.lane_paths()
        )
        # A fresh worktree lacks an ignored handoff directory, and the runner writes its handoff there.
        handoff_path.parent.mkdir(parents=True, exist_ok=True)
        lane_workspace.provision(self.workspace, queue_policy.get("lane_setup") or [], self.environ)
        # The judged tree must be the shipped tree, so setup may leave only files Git ignores.
        left = policy.git_dirty_paths(self.workspace.path)
        if left:
            raise lane_workspace.LaneWorkspaceError(
                "lane_setup left files Git doesn't ignore, which the clean-end check would refuse: "
                + ", ".join(left)
                + ". Add them to .gitignore, or have lane_setup write them elsewhere"
            )
        return left

    def start_runner(self, request: run_next.Launch, finished: queue.Queue[Finished]) -> None:
        """Start the runner, leading its own process group, and wait for it in a thread that reports to *finished*.

        A runner that can't start, or that outlives its timeout (its whole group is then killed),
        is reported as the error, which the lane's steps handle where they wait, as ``run_next``'s
        handle its launcher's.
        """
        try:
            process = subprocess.Popen(request.command, cwd=request.cwd, shell=True, env=request.env, start_new_session=True)
        except Exception as error:  # noqa: BLE001 - handed to the lane's steps, which fail the slice
            finished.put((self, error))
            return
        self.process = process
        threading.Thread(target=self._wait, args=(process, request.timeout_seconds, finished), daemon=True).start()

    def _wait(self, process: subprocess.Popen[Any], timeout_seconds: float, finished: queue.Queue[Finished]) -> None:
        outcome: int | BaseException
        try:
            # communicate(), as subprocess.run waits, so a timeout reads as run_next's does.
            process.communicate(timeout=timeout_seconds)
            outcome = process.returncode
        except subprocess.TimeoutExpired as error:
            lane_workspace.stop_process_group(process)
            outcome = error
        except BaseException as error:  # noqa: BLE001 - reported, so the controller never waits on a lane forever
            outcome = error
        # Once its leader is reaped, its group id may be reused, so an interrupt mustn't signal it.
        self.process = None
        finished.put((self, outcome))

    def judging_queue(self, queue_data: dict) -> dict:
        """The queue as the lanes that ended left it, with those still running seen as not yet started."""
        others = {lane.slice_id for lane in self.controller.lanes if lane is not self}
        return judging_view(self.controller.store.load(), others)

    def settle(self, queue_status: str, head_sha: str, handoff_relative: str) -> Optional[run_next.Failure]:
        record, workspace = self._open_record(), self._workspace()
        if queue_status == "done":
            left = lane_workspace.lane_uncommitted_changes(workspace, handoff_relative, self.environ)
            if handoff_edited_after_commit(workspace.path, handoff_relative, self.environ):
                left = sorted({*left, policy.normalize_repo_path(handoff_relative)})
            if left:
                return run_next.Failure(
                    f"Lane for slice {record.slice_id} left uncommitted changes, which integration would drop: "
                    + ", ".join(left)
                    + f". Its worktree is kept at {workspace.path}.",
                    "lane_uncommitted_changes",
                    REFUSED,
                )
        self._write(lane_recovery.judged(record, head_sha, queue_status, _now()))
        if queue_status != "done":
            return None
        return self._integrate(head_sha)

    def _integrate(self, head_sha: str) -> Optional[run_next.Failure]:
        """Land the judged head: a fast-forward, or a validated merge (SPEC-014 "Integration")."""
        record = self._open_record()
        head = _git(self.repo_root, self.environ, "rev-parse", "--verify", "HEAD^{commit}")
        plan = plan_integration(
            integration_ref=record.integration_ref,
            branch=current_branch(self.repo_root, self.environ),
            head=head.stdout.strip() if head.returncode == 0 else None,
            base_sha=record.base_sha,
            integrated_head=self.controller.integrated_head,
        )
        method = (
            lane_recovery.IntegrationMethod.MERGE if isinstance(plan, MergeOnto) else lane_recovery.IntegrationMethod.FAST_FORWARD
        )
        record = self._write(lane_recovery.integration_started(record, method, _now()))
        failure: Optional[run_next.Failure]
        if isinstance(plan, IntegrationRefused):
            failure = supervisor_failure(record.slice_id, plan.problem, record.worktree)
        elif isinstance(plan, FastForward):
            failure = self._fast_forward(record, head_sha)
        else:
            failure = self._merge(record, plan.head, head_sha)
        outcome = lane_recovery.IntegrationOutcome.REFUSED if failure else lane_recovery.IntegrationOutcome.LANDED
        self._write(lane_recovery.integration_finished(record, outcome, _now()))
        if failure is None:
            landed = _git(self.repo_root, self.environ, "rev-parse", "--verify", "HEAD^{commit}")
            self.controller.integrated_head = landed.stdout.strip() if landed.returncode == 0 else None
        return failure

    def _fast_forward(self, record: lane_recovery.AttemptRecord, commit: str) -> Optional[run_next.Failure]:
        merged = _git(self.repo_root, self.environ, "merge", "--ff-only", "--quiet", commit)
        if merged.returncode != 0:
            output = (merged.stderr or merged.stdout).strip() or "no output"
            return supervisor_failure(record.slice_id, f"git merge --ff-only {commit} failed: {output}", record.worktree)
        return None

    def _merge(self, record: lane_recovery.AttemptRecord, onto: str, head_sha: str) -> Optional[run_next.Failure]:
        """Merge the judged head onto *onto* in a scratch worktree, validate it there, then fast-forward the branch to it.

        The scratch worktree is fresh and provisioned with ``lane_setup``, so the validations see the
        merge commit's tree and nothing the lane's runner left in its own worktree, ignored files
        included. The branch moves only once they pass, so a conflict or a failed validation leaves it
        where it was: that is the merge undone. The lane's own worktree isn't touched.
        """
        if lane_workspace.is_ancestor(self.repo_root, head_sha, onto, self.environ):
            return None  # the branch already contains the judged head, such as a lane that made no commit
        scratch = merge_worktree(record.worktree)
        added = _git(self.repo_root, self.environ, "worktree", "add", "--quiet", "--detach", str(scratch), onto)
        if added.returncode != 0:
            return supervisor_failure(
                record.slice_id, f"git worktree add {scratch} failed: {added.stderr.strip()}", record.worktree
            )
        failure = self._merge_in(scratch, record, onto, head_sha)
        remove_merge_worktree(self.repo_root, scratch, self.environ)
        return failure

    def _merge_in(
        self, scratch: Path, record: lane_recovery.AttemptRecord, onto: str, head_sha: str
    ) -> Optional[run_next.Failure]:
        message = merge_message(record.slice_id, record.attempt_id)
        merged = _git(scratch, self.environ, "merge", "--no-ff", "--no-edit", "-m", message, head_sha)
        if merged.returncode != 0:
            conflicted = _git(scratch, self.environ, "diff", "--name-only", "--diff-filter=U").stdout.splitlines()
            return merge_failure(
                record.slice_id, record.integration_ref, conflicted, merged.stderr or merged.stdout, record.worktree
            )
        merge_sha = _git(scratch, self.environ, "rev-parse", "--verify", "HEAD^{commit}").stdout.strip()
        workspace = lane_workspace.LaneWorkspace(record.slice_id, record.attempt_id, onto, scratch, "")
        try:
            lane_workspace.provision(workspace, self.queue_policy.get("lane_setup") or [], self.environ)
        except lane_workspace.LaneSetupFailed as failed:
            return supervisor_failure(record.slice_id, f"in the merge's worktree, {failed}", record.worktree)
        try:
            lane_workspace.provision(workspace, self.queue_policy.get("integration_validations") or [], self.environ)
        except lane_workspace.LaneSetupFailed as failed:
            return validation_failure(record.slice_id, failed, merge_sha, record.integration_ref, record.worktree)
        if current_branch(self.repo_root, self.environ) != record.integration_ref:
            return supervisor_failure(
                record.slice_id, f"the repository is no longer on {record.integration_ref}", record.worktree
            )
        failure = self._fast_forward(record, merge_sha)
        if failure is None:
            self.merge_commit = merge_sha
        return failure

    def abort_merge(self) -> None:
        """After an interrupt: remove the scratch worktree of a merge this lane had begun, if any."""
        record = self._open_record()
        if record.integration is not None and record.integration.method is lane_recovery.IntegrationMethod.MERGE:
            remove_merge_worktree(self.repo_root, merge_worktree(record.worktree), self.environ)

    def recorded(self, queue_status: str, reason: str, handoff_path: Path) -> None:
        """Copy the handoff, close the record, and remove a done lane's worktree. A failure here is a warning."""
        record, workspace = self.record, self.workspace
        kept = True
        try:
            if record is None or workspace is None:
                return
            self._write(lane_recovery.closed(record, queue_status, reason, _now()))
            carry_handoff(self.repo_root, workspace.path, handoff_path, self.environ, drop_untracked=queue_status == "done")
            if queue_status == "done":
                assert record.judgement is not None  # settle judged it
                lane_workspace.retain_or_remove(
                    self.repo_root, workspace, self.environ, done_and_integrated=True, recorded_head=record.judgement.head
                )
                kept = False
        except Exception as error:
            print(f"warning: after recording slice {record.slice_id if record else '?'}: {error}", file=sys.stderr)
        finally:
            self._finish(kept)

    def failed(self, failure: run_next.Failure, write_error: Optional[str], handoff_path: Path) -> None:
        """Copy the handoff and close the record as failed. The worktree is kept for a person."""
        record, workspace = self.record, self.workspace
        try:
            # When the queue refused the failure too, the slice stays in_progress and reconcile closes the record.
            if record is not None and record.is_open and write_error is None:
                self._write(lane_recovery.closed(record, "failed", f"{failure.code}: {failure.reason}", _now()))
            if workspace is not None:
                carry_handoff(self.repo_root, workspace.path, handoff_path, self.environ, drop_untracked=False)
        except Exception as error:
            print(f"warning: after failing slice {record.slice_id if record else '?'}: {error}", file=sys.stderr)
        finally:
            self._finish(kept=True)

    def report(self, report: dict) -> dict:
        """The decision report, with the lane that ran the slice and whether its worktree is kept (SPEC-014)."""
        return report if self.lane_report is None else report | {LANE_REPORT_KEY: self.lane_report}

    # --- helpers -----------------------------------------------------------------------------------

    def _open_record(self) -> lane_recovery.AttemptRecord:
        assert self.record is not None, "no attempt in flight"
        return self.record

    def _workspace(self) -> lane_workspace.LaneWorkspace:
        assert self.workspace is not None, "no lane worktree"
        return self.workspace

    def _write(self, record: lane_recovery.AttemptRecord) -> lane_recovery.AttemptRecord:
        lane_recovery.write_record(self.lane_root, record)
        self.record = record
        return record

    def _finish(self, kept: bool) -> None:
        workspace = self.workspace
        if workspace is not None:
            self.lane_report = {
                "attempt_id": workspace.attempt_id,
                "worktree": str(workspace.path),
                "branch": workspace.branch,
                "worktree_kept": kept,
                "merge_commit": self.merge_commit,
            }
        self.record, self.process = None, None


def _git(cwd: Path, environ: Mapping[str, str], *args: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(["git", *args], cwd=cwd, env=dict(environ), capture_output=True, text=True, check=False)


def remove_merge_worktree(repo_root: Path, scratch: Path, environ: Mapping[str, str]) -> bool:
    """Remove a merge's scratch worktree, which holds nothing judged. A failure is a warning; True when it was there and went."""
    if not scratch.exists():
        return False
    removed = _git(repo_root, environ, "worktree", "remove", "--force", str(scratch))
    if removed.returncode != 0:
        print(f"warning: couldn't remove the merge worktree {scratch}: {removed.stderr.strip()}", file=sys.stderr)
        return False
    return True


def current_branch(repo_root: Path, environ: Mapping[str, str]) -> Optional[str]:
    """The full ref of the branch the repository's worktree has checked out, or None when ``HEAD`` is detached."""
    result = _git(repo_root, environ, "symbolic-ref", "-q", "HEAD")
    return result.stdout.strip() if result.returncode == 0 else None


def handoff_edited_after_commit(lane: Path, handoff_relative: str, environ: Mapping[str, str]) -> bool:
    """Whether the handoff is tracked in the lane and has changes its runner didn't commit."""
    status = _git(lane, environ, "status", "--porcelain", "--", handoff_relative).stdout
    return any(line and not line.startswith("??") for line in status.splitlines())


def carry_handoff(repo_root: Path, lane: Path, handoff_path: Path, environ: Mapping[str, str], *, drop_untracked: bool) -> None:
    """Copy the lane's handoff to where run_next leaves it, in the repository's worktree, unless one is there.

    Only a regular file inside the lane is copied, never a symbolic link. With ``drop_untracked``,
    an untracked handoff is then deleted from the lane, so its worktree can be removed.
    """
    try:
        relative = handoff_path.relative_to(lane)
    except ValueError:
        return  # a --handoff-dir outside the repository: run_next and the lane write the same file
    if handoff_path.is_symlink() or not handoff_path.is_file() or not handoff_path.resolve().is_relative_to(lane):
        return
    target = repo_root / relative
    if not (target.exists() or target.is_symlink()):
        target.parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(handoff_path, target)
    if drop_untracked and not _git(lane, environ, "ls-files", "--", relative.as_posix()).stdout.strip():
        handoff_path.unlink()


# ---------------------------------------------------------------------------------------------------
# The command
# ---------------------------------------------------------------------------------------------------


def main(
    argv: Optional[Sequence[str]] = None,
    *,
    repo_root: Optional[Path] = None,
    environ: Optional[Mapping[str, str]] = None,
) -> int:
    """Run lanes. ``repo_root`` defaults to ``REPO_ROOT``, read when called, and ``environ`` to ``os.environ``."""
    args = parse_args(argv)
    repo_root = REPO_ROOT if repo_root is None else repo_root
    environ = os.environ if environ is None else environ
    for warning in settings.legacy_env_warnings(environ):
        print(warning, file=sys.stderr)
    try:
        runner_profile.refuse_if_nested(environ, "run_lanes")
        board = lane_recovery.board_refusal(args.kanban_board)
        if board:
            print(board.message, file=sys.stderr)
            return REFUSED
        if args.dry_run:
            return _start(args, repo_root=repo_root, environ=environ)
        with runner_profile.run_lock(environ):
            return _start(args, repo_root=repo_root, environ=environ)
    except runner_profile.ProfileRefused as error:
        print(f"stop: {error}", file=sys.stderr)
        return EX_CONFIG


def _start(args: argparse.Namespace, *, repo_root: Path, environ: Mapping[str, str]) -> int:
    if args.single_slice and args.autonomous_limit is not None:
        # run_next refuses this before anything else, and so does run_lanes.
        print("stop: --single-slice runs one slice and refuses --autonomous-limit.", file=sys.stderr)
        return EX_USAGE
    queue_path = repo_root / args.queue
    lane_root = lane_workspace.lane_root(repo_root, environ)
    if args.reconcile:
        return _reconcile(args, repo_root=repo_root, environ=environ, queue_path=queue_path, lane_root=lane_root)
    attempts = lane_recovery.read_records(lane_root)
    queue_data = lane_recovery.load_queue_to_reconcile(queue_path)
    refusal = lane_recovery.start_refusal(queue_data, attempts)
    if refusal:
        print(refusal.message, file=sys.stderr)
        return REFUSED
    # Read through the settings registry (SPEC-008), as run_next reads its own settings.
    sources = settings.Sources(
        entry_point="run_lanes",
        flags=vars(args),
        environ=environ,
        repository=settings.repository_values(queue_data["policy"]),
    )
    policy_max_lanes = settings.resolve("max_lanes", sources).value
    ceiling = resolve_ceiling(policy_max_lanes, settings.resolve("lower_max_lanes", sources).value)
    if isinstance(ceiling, CeilingRefusal):
        print(ceiling.message, file=sys.stderr)
        return ceiling.exit_code
    refused = integration_refusal(policy_max_lanes, settings.resolve("integration_validations", sources).value or [])
    if refused:
        print(refused, file=sys.stderr)
        return EX_CONFIG
    integration_ref = current_branch(repo_root, environ)
    if integration_ref is None:
        print("stop: HEAD is detached. Lanes land on a branch: check out the branch they should land on.", file=sys.stderr)
        return REFUSED
    if args.dry_run:
        # The run's slice limit, as run_next's _supervise computes it.
        budget = (
            1
            if args.single_slice
            else run_next.autonomous_limit(
                settings.resolve("autonomous_limit", sources).value, queue_data["policy"]["consecutive_autonomous_limit"]
            )
        )
        for line in admission_lines(queue_data, ceiling.lanes, budget):
            print(line, file=sys.stderr)
    lanes = LaneRun(
        repo_root, environ, queue_path=queue_path, lane_root=lane_root, integration_ref=integration_ref, ceiling=ceiling.lanes
    )
    with lane_recovery.interrupt_handling(lanes.running, lanes.interrupted):
        return run_next._run(args, repo_root=repo_root, environ=environ, workspace=lanes)


def _reconcile(
    args: argparse.Namespace, *, repo_root: Path, environ: Mapping[str, str], queue_path: Path, lane_root: Path
) -> int:
    """Resolve every in_progress slice from the attempt records; remove a reconciled done slice's worktree."""
    if args.dry_run:
        loaded = lane_recovery.read_records(lane_root)
        queue_data = lane_recovery.load_queue_to_reconcile(queue_path)
        records = [item for item in loaded if isinstance(item, lane_recovery.AttemptRecord)]
        unreadable = [item for item in loaded if isinstance(item, lane_recovery.UnreadableAttempt)]
        plan = lane_recovery.decide_reconcile(queue_data, lane_recovery.gather_facts(repo_root, records, environ), unreadable)
        print(json.dumps({"reconcile": lane_recovery.plan_report(plan), "applied": False}, indent=2))
        return 0
    plan = lane_recovery.reconcile(repo_root, queue_path, lane_root, environ, now=_now())
    by_id = {
        item.attempt_id: item for item in lane_recovery.read_records(lane_root) if isinstance(item, lane_recovery.AttemptRecord)
    }
    removed: list[str] = []
    kept: list[dict[str, str]] = []
    for resolution in plan.slices:
        for attempt_id in resolution.attempt_ids:
            if attempt_id in by_id and remove_merge_worktree(repo_root, merge_worktree(by_id[attempt_id].worktree), environ):
                removed.append(str(merge_worktree(by_id[attempt_id].worktree)))
        if resolution.queue_status != "done":
            continue
        record = by_id[resolution.attempt_ids[0]]
        if not resolution.worktrees:
            continue
        assert record.judgement is not None  # reconcile marks done only a judged head
        workspace = lane_workspace.LaneWorkspace(
            slice_id=record.slice_id,
            attempt_id=record.attempt_id,
            base_sha=record.base_sha,
            path=record.worktree,
            branch=record.branch,
        )
        try:
            pattern = policy.make_handoff_filename(record.slice_id, "*")
            for handoff in sorted((record.worktree / args.handoff_dir).glob(pattern)):
                carry_handoff(repo_root, record.worktree, handoff, environ, drop_untracked=True)
            lane_workspace.retain_or_remove(
                repo_root, workspace, environ, done_and_integrated=True, recorded_head=record.judgement.head
            )
        except (OSError, lane_workspace.LaneWorkspaceError) as error:
            kept.append({"worktree": str(record.worktree), "reason": str(error)})
        else:
            removed.append(str(record.worktree))
    report = {"reconcile": lane_recovery.plan_report(plan), "applied": True, "removed_worktrees": removed, "kept_worktrees": kept}
    print(json.dumps(report, indent=2))
    return 0


def _cli_entry(argv: Optional[Sequence[str]] = None) -> int:
    try:
        return main(argv)
    except KeyboardInterrupt as error:
        for note in getattr(error, "__notes__", []):
            print(f"stop: {note}", file=sys.stderr)
        return interrupted_exit_code(error)
    except (
        policy.ConfigError,
        kanban_projection.ProjectionError,
        lane_workspace.LaneWorkspaceError,
        lane_recovery.AttemptRecordError,
    ) as error:
        print(f"stop: {error}", file=sys.stderr)
        return REFUSED


if __name__ == "__main__":
    raise SystemExit(_cli_entry())
