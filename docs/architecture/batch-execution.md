# SPEC-016: batch execution as an extension of supervised lanes

Status: **proposed, not implemented** (2026-12-02), in the pull request that adds it. Nothing in this spec exists yet. Merging that pull request, with a person's approving review, accepts the plan and the decisions listed under "Decisions this spec asks for". Each delivery slice below is still its own pull request with its own approval. A slice marked *owner gate* needs a person's decision before the agent starts it.

Related: [SPEC-014](supervised-lanes.md) (lanes, lane plans, `run_lanes`, benchmark lanes F and G), [the run_lanes reference](../reference/run-lanes.md), [SPEC-001](control-plane.md) section D (delegation), [SPEC-002](agent-plugin.md) (one plugin for Claude Code, Codex and Hermes), [the Symphony decision](symphony-decision.md) (RA-SYM-004, the Codex App Server), [the roadmap](../roadmap.md).

Provenance: this spec supersedes the closed pull requests #273 ("native batch execution", proposed as SPEC-011 with RA-STRAT-001 to 004) and #275 (a read-only `batch_plan.py` gate and a "portable batch experience" page). SPEC-011 is now [the Symphony decision](symphony-decision.md), so those names and IDs are retired.

## The request

#273 asked how Boundroom should treat runner-native batch work, such as Claude Code's `/batch`, Codex multi-agent runs and Hermes delegation: tools that split a task, run parallel agents in worktrees and open pull requests. Its answer was that Boundroom should keep authority (what may run, scope, budgets, judging, continuation) and let a runner execute an approved list of units. #275 added a runner-neutral plan format, a read-only check of it against the queue, and one operator flow for all three harnesses: plan, check, approve, run, review.

Since then, SPEC-014 made supervised lanes the way the supervisor runs work in parallel and delegates inside a slice. A separate batch plan would duplicate the lane plan. The owner closed both pull requests on 2026-12-02 and asked for the batch idea again as an extension of SPEC-014.

This spec does three things:

1. It maps each part of #273 and #275 onto what SPEC-014 already built.
2. It proposes the few additions lanes don't have: a portable, machine-readable plan view, a guard that the run matches the preview a person approved, an offline lane plan check, and per-harness guidance for turning native decomposition into a lane plan.
3. It lists what it explicitly doesn't add.

## Terms

- **Batch.** Several pieces of work run together under one supervised run. Under this spec a batch is always one `run_lanes` run: several queued slices as lanes, or one delegating slice's children as child lanes, or both. It is not a new object, file or queue entry.
- **Runner-native batch.** A harness's own way to split and parallelize work: Claude Code's `/batch` or Workflow scripts, Codex multi-agent runs, Hermes `delegate_task` or swarm. This spec doesn't verify any of their syntax or behavior. RA-BATCH-002 does that on pinned builds.
- **Plan view.** The proposed JSON form of what `run_lanes --dry-run` would do (RA-BATCH-003). It is a read-only preview, not an approval and not a plan format a runner writes.

## What SPEC-014 already covers

Most of #273's lifecycle (plan, authorize, execute, verify) exists today for a run on the JSON queue:

| #273 / #275 asked for | What exists now |
| --- | --- |
| Units bound to approved slices; refuse unknown or not-queued units | Lane admission runs only queued slices that pass `policy.next_slice_eligibility`, in queue order. Nothing outside the queue can be admitted. |
| A read-only decomposition from a planner | A delegating slice's runner hands `run_lanes` a `lane_plan` in its handoff (RA-LANE-007). Any runner `run_agent.sh` starts, Claude Code, Codex or Hermes, can write one. The plan is runner-neutral: it names no runner. |
| Refuse wider paths, new commands, larger budgets | `lane_plan.check_plan`: child paths inside the parent's and clear of supervisor-owned paths, validations among the parent's, file budgets summing to no more than the parent's, at most `max_children`, dependencies known and acyclic. A broken plan fails the slice with `lane_plan_invalid` before any child runs. |
| A concurrency ceiling | `policy.max_lanes` (1 to 8), lowered but never raised by `--max-lanes`; `delegation.max_lanes` for children; the run's autonomous budget counts every lane. |
| Overlapping edits | Overlapping slices or children don't run together. The later one is held and runs after, instead of being refused. `exclusive` runs a slice alone. |
| Isolated worktrees, least privilege | Each lane and child lane gets its own worktree, a runner profile from its checked record only, and no push. |
| Executor can't add work or chain the next slice | Only the supervisor admits slices and starts child lanes. A child lane can't delegate. Every runner runs under the run lock with the nested-run variable set. |
| One receipt per unit | Each lane and child has an attempt record, a handoff and a verdict; the decision report's `lane` and `delegation` blocks list them. Child lanes are attempt evidence, never queue entries. |
| Independent verification | Every lane and child is judged by `run_next`'s gates in its own worktree; a delegating parent is judged again as one slice; `policy.integration_validations` run at the commit that lands. |
| Partial failure, cancellation, restart | Distinct verdicts per lane and child; checkpoint refs; `--reconcile` and `--recover`; Ctrl-C, `SIGTERM` and `SIGHUP` stop runners by process group. |
| No automatic merge or release | Lanes land on the repository's own branch, which reaches `main` through a reviewed pull request (SPEC-014 decision 5). |
| Benchmark against today's supervisor | Benchmark lanes F (parallel children) and G (sequential children) against control lane B (RA-LANE-010). |

## What stays true

Nothing in this spec relaxes a SPEC-014 invariant or an AGENTS.md rule. Each delivery slice tests the ones it touches.

1. **Supervisor gates stay.** Every lane and child lane is judged by the same gates as today. No slice in this spec adds a path to `done` that skips one.
2. **One run lock.** `run_lanes` holds the run lock for the whole run, and every runner runs under it with the nested-run variable set.
3. **Only the supervisor admits slices and starts child lanes.** No runner, sub-agent, workflow, native batch tool or plugin skill admits a slice, starts a lane or marks one done.
4. **A child lane can't delegate.** A `lane_plan` in a child's handoff still fails that child.
5. **Child lanes are attempt evidence, never queue entries.** The plan view and the offline check write nothing to the queue, the handoff directory or the lane root.
6. **The queue stays the authority.** No new queue, task store, approval store or batch manifest of record. The plan view is a preview computed from the queue and Git, not a store.
7. **Enabling `delegation` or raising `max_lanes` is a spend change.** Adding `delegation` to any queue's slice, or raising `max_lanes` above 1, needs a person's approval, as SPEC-014 and AGENTS.md say. No slice here enables either in any queue.
8. **`run_next` is unchanged.** It still refuses a slice with `delegation`.
9. **Native execution doesn't land by itself.** A runner-native batch tool used inside a lane is agent-native delegation. Its work counts only if it ends as commits on that lane's branch, judged by the lane's gates. The lane's no-push guard still applies, so a native tool's push or pull request step fails inside a lane.

## What this spec adds

### A portable plan view (RA-BATCH-003)

Today `run_lanes --dry-run` prints its admission preview as text on stderr. A harness skill, a Workflow script and a person each read it differently. #275 wanted one machine-readable answer that is the same whichever harness asks.

Proposed: `run_lanes --dry-run --plan-out PATH` also writes the preview as JSON. It holds:

- `version`, the repository's id as the lane root names it, the branch, and the head commit;
- the queue's path and the SHA-256 of its bytes;
- the lane ceiling and the run's budget, after flags;
- the slices it would admit first, the slices it would hold and why (`overlap`, `held`, `exclusive`, `ceiling`, `budget`), and the queued slices after them, in queue order, each with its `allowed_paths`, `exclusive` and `delegation` limits;
- the worst-case session time, as the text preview computes it;
- `"execution_started": false`;
- `digest`, the SHA-256 of the canonical JSON of every field above.

It names no runner, so Claude Code, Codex and Hermes get the same view. It can't list child lanes, because a lane plan exists only after the delegating slice's runner writes it. For such a slice it lists the limits the plan must keep. Admission is recomputed as lanes start and end, so the view shows the first admission and the candidates, not a fixed schedule.

### A guard that the run matches the preview (RA-BATCH-005)

#275 refused a stale queue digest or base commit. Lanes have the same gap: a person reads a dry run, says yes, and the queue or branch changes before the run starts.

Proposed: `run_lanes --expect-plan DIGEST` recomputes the plan view before it claims anything and refuses, exit 2, when the digest differs. It only narrows what a run may do, like `--max-lanes`. It doesn't replace the run-time queue-edit rules: once the run has started, an edit is handled as today. A new reason code for the refusal joins the vocabulary (`automation/vocabulary/terms.json`), and the flag joins the settings registry.

### An offline lane plan check (RA-BATCH-004)

#275's gate checked a candidate offline, with no runner started. The lane plan has the same need: a person, or a native planner outside a run, drafts a decomposition and wants to know whether it would pass before spending runner sessions.

Proposed: a read-only command that runs `lane_plan.check_plan` on a candidate `lane_plan` against one slice of the queue and prints deterministic JSON with the refusals, `"admissible": true|false` and `"execution_started": false`. It reuses the live check and its schema; it adds no rule and no format. A pass grants nothing: `run_lanes` checks the plan again in the run, including the symbolic-link check, which needs the lane's worktree, and the budget, which depends on the run.

### Runner-native batch, mapped onto lanes (RA-BATCH-002, RA-BATCH-006)

A runner-native batch tool fits lanes in one place: **planning**. Inside a delegating slice's planning session, a runner may use its native decomposition to produce the `lane_plan` it hands the supervisor. The supervisor, not the native tool, then runs the children as child lanes.

| Harness | What it may do under this spec | What it may not do |
| --- | --- | --- |
| Claude Code | Use `/batch`'s planning, or a Workflow script, inside a delegating slice's session to write a `lane_plan`; use sub-agents inside any lane as agent-native delegation | Run the units itself as the batch, push, open pull requests from a lane, or start `run_lanes` or `run_next` |
| Codex | The same, with its multi-agent or `exec` interfaces | The same |
| Hermes | The same, with `delegate_task` | The same; and no Hermes board becomes a task source. `run_lanes` refuses boards. |

RA-BATCH-002 probes each harness on a pinned build, in a disposable environment. It records, as supported or unsupported with the version: whether the native planner can produce a decomposition with no side effects, whether its output converts to a valid `lane_plan`, and what the native tool does inside a lane under the no-push guard. RA-BATCH-006 then adds per-harness notes to the workflow guide and the `boundroom-run-lanes` skill: show the plan view, get the person's go-ahead, run with `--expect-plan`, and, for a delegating slice, how to write the plan. Like every skill, that is guidance; `run_lanes` and its gates are the enforcement.

### #275's portable flow, on lanes

| #275 step | Under this spec |
| --- | --- |
| Plan | A person writes queue slices, or a delegating slice's runner writes a `lane_plan`, possibly with native decomposition |
| Check | `run_lanes --dry-run --plan-out` (RA-BATCH-003); the offline lane plan check (RA-BATCH-004) |
| Approve | The reviewed queue change, with `max_lanes` and `delegation` as owner gates; the person's go-ahead on a plan view's digest |
| Run | `run_lanes --expect-plan DIGEST` (RA-BATCH-005) |
| Verify and review | The decision reports and attempt records; the repository's pull request with a person's approval |

There is no `boundroom batch` command. `run_lanes` is the command.

## What this spec doesn't add

- **No second plan format.** No `BatchPlan` or `BatchUnit`. The queue describes slices and `lane-plan.schema.json` describes children.
- **No runner-native execution strategy.** No adapter lets a native tool run a batch's units as the supervisor's lanes. #273's RA-STRAT-003 adapter is dropped.
- **No approval record.** No signed manifest, approver identity or approval store. Approval stays where it is: the queue's reviewed pull request, the owner gates, and the person who starts the run.
- **No new runner selection.** Harness choice stays with `run_agent.sh` and `BOUNDROOM_AGENT_RUNNER`.
- **No board support.** `run_lanes` still refuses `--board` and `--kanban-board`.
- **No per-unit pull requests.** Lanes land on the repository's branch (SPEC-014 decision 5).
- **No scheduler, daemon, schedule or automatic rerun.** Running `run_lanes` on a schedule still needs a person's approval.
- **No change to `run_next`, the queue schema or the lane plan checks.**

## Delivery slices

| Slice | What | Needs | Exit condition |
| --- | --- | --- | --- |
| RA-BATCH-001 | This spec | — | Merged with a person's approval |
| RA-BATCH-002 | *Owner gate:* capability probes of Claude Code, Codex and Hermes native batch on pinned builds, in disposable environments | 001 | A versioned report per harness; each capability marked supported or unsupported with evidence; no production change |
| RA-BATCH-003 | The plan view: `run_lanes --dry-run --plan-out PATH` | 001 | Output-based tests: the same queue and head give byte-identical JSON and digest whichever runner is configured; the text preview is unchanged; nothing is claimed or written but the file |
| RA-BATCH-004 | The offline lane plan check, reusing `lane_plan.check_plan` | 001 | Tests that its verdict equals `run_lanes`'s plan check on the same plan, slice and budget; it starts nothing and writes nothing |
| RA-BATCH-005 | `run_lanes --expect-plan DIGEST` | 003 | Tests that a changed queue byte, head, ceiling or budget refuses with exit 2 before any claim; that a matching digest runs exactly as without the flag; the reason code is in the vocabulary |
| RA-BATCH-006 | Per-harness notes in the workflow guide and the `boundroom-run-lanes` skill | 002, 003, 005 | The skill shows the plan view and runs with `--expect-plan`; notes only for harnesses RA-BATCH-002 marked supported; the skill reaches users with the next plugin release |
| RA-BATCH-007 | *Owner gate:* a benchmark variant of lane F whose planning session uses a runner-native planner | 002, RA-LANE-012 | An owner-approved, cost-capped run; plan-valid rate and verified outcome reported against F and B |

Merging RA-BATCH-003 to 006 changes nothing in any repository until a person runs the new flags. None of them enables `delegation` or raises `max_lanes`.

### What becomes of #275's `batch_plan.py`

`batch_plan.py` is not merged, and no code lands with this spec. These parts carry into later slices, after this spec is approved:

- **The deterministic JSON result with `execution_started: false`**, and the test that gives the same input to the Claude Code, Codex and Hermes modes and requires the same answer: into RA-BATCH-003 and RA-BATCH-004.
- **The binding to the queue's SHA-256 and the observed head commit** (`stale_queue_digest`, `stale_base_sha`): into the plan view's digest and RA-BATCH-005.
- **The offline, no-runner check of a candidate decomposition**: into RA-BATCH-004, on the lane plan.

These checks already exist in lanes and are not reimplemented: plan schema, queue integrity, unknown or not-queued slice, unsafe path, unmet dependency, duplicate ids and concurrency ceiling. These are dropped: the copy of each slice's contract into the plan and the comparison back (`scope_mismatch`, `validation_mismatch`, `dependency_mismatch`, `proof_mismatch`), because the supervisor reads the contract from the queue itself; the `runner` input, because the plan names no runner; and the refusal of dependency-ordered overlaps, because lanes hold them instead.

## Negative paths the slices must test

| Scenario | Required result |
| --- | --- |
| A native planner proposes a child outside the parent's paths, a new command or a larger budget | `lane_plan_invalid` before any child runs (exists); the offline check reports the same refusal |
| The queue or head changes between the preview and the run | `--expect-plan` refuses, exit 2, before any claim |
| A native tool inside a lane pushes or opens a pull request | The push fails under the no-push guard (exists); nothing lands but the lane's judged head |
| A native tool inside a lane commits outside the lane's scope | The lane fails its scope gate (exists) |
| A child's handoff carries a `lane_plan` | That child fails (exists) |
| A native tool starts `run_next` or `run_lanes` | Refused by the nested-run check and the run lock (exists) |
| The plan view is produced under different configured runners | Byte-identical output |
| A harness can't plan without side effects | RA-BATCH-002 marks it unsupported; RA-BATCH-006 gives it no batch notes |

## Performance

RA-BATCH-003 and RA-BATCH-005 add work to `run_lanes`'s start: one SHA-256 of the queue bytes, which are already read, and the head commit, which `run_lanes` already resolves. Neither grows with handoff count or repository size; the view grows with the number of queued slices, as the text preview does. RA-BATCH-004 runs only when a person asks. Each pull request says so, as AGENTS.md requires.

## Decisions this spec asks for

Merging this spec records these decisions. A reviewer who disagrees with one should say so in review.

1. **Lanes are the batch.** Batch work is a `run_lanes` run; no separate batch plan format, manifest or command.
2. **Native tools plan; the supervisor executes.** A runner-native batch tool may help write a lane plan, and may run inside one lane as agent-native delegation. It never runs units as supervisor lanes.
3. **#273 and #275 are superseded.** RA-STRAT-001 to 004 and #275's next slices are retired in favor of RA-BATCH-001 to 007.

## Open questions for the owner

1. **Ordering.** RA-BATCH-003 to 006 expand the supervisor, so AGENTS.md puts them behind the P0 gate. SPEC-014 decision 1 moved its lane slices ahead at your request. Should these follow SPEC-014 ahead of P0, or wait? RA-BATCH-007 is benchmark work and falls under the benchmark exemption. Is RA-BATCH-002, capability research, exempt too?
2. **Where to probe Codex and Hermes.** On your machine only Claude Code is approved. RA-BATCH-002 needs a disposable environment elsewhere for Codex and Hermes, or it covers Claude Code only. Which?
3. **Spend for the probes and the benchmark.** RA-BATCH-002 and RA-BATCH-007 use models. Each needs your approval of tool, model, provider and budget.
4. **A recorded approval.** Is the person's go-ahead on a digest enough, or do you want the approval recorded, for example in the decision report? A stored approval record would need its own design decision.
5. **A slice selector.** #275 let an operator name the exact slices in a batch. Lanes take queue order. Should `run_lanes` gain a flag that narrows admission to named slices, never widening it? This spec doesn't propose one.
6. **RA-BATCH-004.** Is the offline lane plan check worth its own command, or is the plan check inside `run_lanes` enough?
