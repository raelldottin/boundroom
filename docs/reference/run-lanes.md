# Running slices in lanes

`automation/supervisor/run_lanes.py` runs queued slices the way `run_next.py` does, with each slice in its own Git worktree, a **lane** ([SPEC-014](../architecture/supervised-lanes.md)). When the queue's `policy.max_lanes` is above 1, it runs **several lanes at once**. It works with the **JSON queue only**.

With one lane, `run_lanes` makes the same queue writes, prints the same decision reports and exits with the same codes as `run_next` over the same queue. Only the fields that name the worktree differ (SPEC-014 invariant 6). `automation/tests/test_run_lanes_parity.py` checks that on a corpus of queues, from a clean `done` to a refusal. The [differences](#how-it-differs-from-run_next) below are the ones the spec asks for.

```
python automation/supervisor/run_lanes.py --queue automation/queue/slices.json --single-slice
python automation/supervisor/run_lanes.py --queue automation/queue/slices.json --max-lanes 2
python automation/supervisor/run_lanes.py --queue automation/queue/slices.json --dry-run
python automation/supervisor/run_lanes.py --queue automation/queue/slices.json --reconcile
```

## Flags

`run_lanes` takes every `run_next` flag, with the same meaning, and two more. The [settings reference](settings.md) lists them all.

| Flag | What it does |
| --- | --- |
| `--max-lanes N` | Lowers the queue's `policy.max_lanes` for this run. It can't raise it: a value above the queue's exits 78, and one below 1 exits 64. |
| `--reconcile` | Resolves the slices an interrupted run left `in_progress`, from the lane attempt records, then stops without running a slice. With `--dry-run`, it prints what it would record and changes nothing. |
| `--board`, `--kanban-board` | Refused with exit 2. Board claims can't be renewed per lane yet (SPEC-014 "Board support"). |

## How many lanes run

Each time a lane starts or ends, `run_lanes` starts as many slices as the smallest of:

- the **ceiling**: the queue's `policy.max_lanes`, 1 when absent, lowered by `--max-lanes`;
- the slices **admissible** now: eligible as `run_next` would see them, with `allowed_paths` that overlap no running lane's and no slice held before them. A slice blocked by an overlap is held and reserves its paths, so a slice later in the queue can't start on them. An `exclusive` slice waits for every running lane and then runs alone;
- what is left of the run's **autonomous budget**: `--autonomous-limit`, or the queue's `consecutive_autonomous_limit`, counts every lane started. `--single-slice` is a budget of one.

`--dry-run` prints which slices it would start, which are held and why, and the worst-case session time, then packages the first slice as `run_next --dry-run` does.

A lane that stops the run, by failing, being blocked, stopping for review or being refused before its claim, closes admission. Lanes already running finish and are judged, and a `done` one is still integrated, because its verdict depends on nothing the stopped lane did (SPEC-014 decision 4). A finished lane is judged against the queue as the lanes that ended left it, with the lanes still running seen as not yet started. So a handoff may recommend a slice another lane is running, the slice `run_next` would have run next, and the run goes on. The run exits with the code of the first lane that stopped it with a code other than 0, in the order they ended, or 0.

One process does the supervising. Every lane's claim, judging, queue writes and integration run in `run_lanes`'s main thread, one at a time; only the wait for each runner happens beside them. A queue write or a merge therefore never races another lane's.

## What a lane does

1. **Before anything**, `run_lanes` refuses a run inside a supervised slice and a board, takes the run lock, and refuses to start while a slice is `in_progress` or a lane attempt record is open or unreadable. It refuses a detached `HEAD`, because a lane lands on a branch, and a queue whose `max_lanes` is above 1 with no `integration_validations` (exit 78).
2. **Admission** picks the slices, as above. With no lane running, the first is the slice `run_next` would pick.
3. **Before the claim**, it refuses a lane worktree kept from an earlier slice, and a repository worktree with changes outside the supervisor's own paths. Then it writes the attempt record.
4. **After the claim**, it makes the lane's worktree from the branch's commit at that moment, on a branch `boundroom/lane/<slice id>/<attempt id>`, and runs the queue's `policy.lane_setup` commands in it, outside the runner's sandbox.
5. **The runner runs in the lane**, in its own process group, with the prompt, runner profile and paths `run_next` would give it in that worktree. The slice is measured, replayed and judged there by `run_next`'s own code.
6. **A `done` verdict lands**, one finished lane at a time, in the order they finish:
   - If the lane left anything uncommitted apart from its handoff, the slice fails with `lane_uncommitted_changes`.
   - If the branch hasn't moved since the lane started, it is fast-forwarded to the lane's judged head. With one lane that is always the case, and the branch ends where `run_next` would leave it, at the same commits.
   - If the branch is where this run's own last integration left it, `run_lanes` merges the judged head onto it with a merge commit of its own (`git merge --no-ff`), with the repository's Git identity and hooks and no trailer. It does that in a scratch worktree beside the lane's, `<attempt id>.merge`, made at the branch's head. The lane's commits keep their SHAs. A conflict fails the slice with `lane_integration_conflict`.
   - In that scratch worktree, at the merge commit, it runs the queue's `policy.lane_setup`, then its `policy.integration_validations`, each with a 30-minute limit. The validations therefore see the merge commit's tree, and nothing a runner left in its own worktree. A failure fails the slice with `lane_integration_validation`.
   - Only then is the branch fast-forwarded to the merge commit. A refused merge never touches the branch, so it is undone by not landing. The scratch worktree is removed either way, and the lane's own worktree is never touched.
   - If anything else moved the branch, such as a person's commit, the slice fails with `supervisor_error`: `run_lanes` merges only onto its own integrations. With one lane the run never moves the branch while a lane runs, so a run of one lane only fast-forwards.
   - Then the queue records `done`, the attempt record is closed, the handoff is copied to the repository's handoff directory, where `run_next` leaves it, and the lane's worktree and branch are removed.
7. **Any other verdict** is recorded as `run_next` records it, and the lane is kept.

Each report about a claimed slice carries a `lane` block naming the attempt, the worktree, its branch, whether the worktree is kept, and `merge_commit`, the merge commit that landed it, or `null`. The decision span's `report_sha256` is the digest of the report without that block.

The lane root, where worktrees and attempt records live, is `$XDG_STATE_HOME/boundroom/lanes/<repository id>/`, or `~/.local/state/boundroom/lanes/<repository id>/`. It must be outside the repository and not reached through a symbolic link.

## How it differs from `run_next`

| Situation | `run_next` | `run_lanes` |
| --- | --- | --- |
| The repository's worktree has a change inside the slice's scope before the run | runs the slice | refuses, exit 2: integration moves the branch |
| The handoff says `done` but the runner left changes uncommitted | records `done` | fails the slice with `lane_uncommitted_changes`: integration takes commits only |
| A slice fails | its commits stay on the repository's branch | its commits stay on the lane's branch, in the kept worktree |
| The worktree a failed slice ran in | is the repository's | is kept, and blocks the next lane until a person removes it |
| `HEAD` is detached | runs | refuses, exit 2 |
| The branch moved while the slice ran | — | merged and validated as above when another lane of the run moved it; the slice fails with `supervisor_error` when anything else did |
| Git refuses the fast-forward, or the repository left the branch | — | fails the slice with `supervisor_error` |
| Ctrl-C, `SIGTERM` or `SIGHUP` | the slice stays `in_progress` | every running lane's process group is stopped, each slice recorded `failed`, exit 130, 143 or 129. A lane whose integration had started stays `in_progress` for `--reconcile`, which can tell whether it landed, and a merge it had begun is abandoned with its scratch worktree. An error inside `run_lanes` stops the running lanes the same way before it stops the run |
| The handoff is committed, then edited again | records the verdict | fails the slice with `lane_uncommitted_changes`: the edit wouldn't land |
| A slice runs past `handoff_timeout_seconds` | its shell is killed | its whole process group is killed |
| The queue holds several slices `in_progress` | refuses: the queue breaks its integrity rules | allowed while each is an open lane attempt's, as during a run of several lanes; otherwise refused the same way |

Telemetry is `run_next`'s: the same spans and metrics, recorded under the entry `run_next`, with each lane's spans kept apart from the others'. Lane spans and metrics come with RA-LANE-009, and `operator_status.py` doesn't list lanes yet either: while several lanes run, it and `evaluate_handoff.py` report the queue as failing its integrity check.

## Queue fields

These are optional. A queue without them runs as before, under `run_next` and `run_lanes` alike.

| Field | Where | What it does |
| --- | --- | --- |
| `max_lanes` | `policy` | The most lanes `run_lanes` may run at once, 1 to 8, 1 when absent. Raising it above 1 is a reviewed change to the queue, and needs `integration_validations`. |
| `lane_setup` | `policy` | Commands run in a fresh lane worktree before its runner starts, such as installing dependencies. A failing command fails the slice with `supervisor_error` before the runner starts, and so does a command that leaves files Git doesn't ignore: the judged tree must be the tree that lands, so ignore what setup makes. |
| `integration_validations` | `policy` | Commands run at a lane's merge commit, in a fresh worktree that `lane_setup` provisioned, before its slice is marked `done`. Required when `max_lanes` is above 1. A fast-forward runs none, because its tree is the one the lane was judged on. They run outside the runner's sandbox, one lane at a time, but possibly while other lanes' runners run: a validation that needs a fixed port or another shared resource needs its slices marked `exclusive`, or `max_lanes` kept at 1. |
| `exclusive` | each slice | `true` runs the slice in a lane alone, for resources the path overlap rule can't see, such as a fixed port. |

## Recovering from an interrupted run

A run that dies, for example by `kill -9`, can leave several slices `in_progress` and their attempt records open. `run_lanes` then refuses to start and says to reconcile, and `run_next` refuses the queue. `run_lanes --reconcile` marks a slice `done` only when its record shows the supervisor's own `done` verdict and that judged head is already on the branch, and removes its worktree. A merge that started and was never recorded as finished is not `done`, and the scratch worktree it left is removed. Every other `in_progress` slice becomes `failed` with `supervisor_error`, and its worktree is kept. The JSON report lists each slice it resolved, the worktrees it removed and any it had to keep.

## Exit codes

See [exit codes](exit-codes.md#automationsupervisorrun_lanespy).

## Cost

Each lane adds, to what `run_next` does for a slice: a `git worktree add` and, for a landed slice, a `git worktree remove` and a branch deletion; the `lane_setup` commands; a fast-forward; a few `git` calls to check the worktree and the branch; one more read of the queue file, to judge against; and a few small attempt-record writes, each flushed to disk. A lane that lands by a merge adds a scratch `git worktree add` and removal, the merge, and the `lane_setup` commands and `integration_validations` there, which can cost as much as a test run. The start check lists the attempt records, which a lane root keeps as evidence, so it grows with the number of attempts. `run_next` gains no work.
