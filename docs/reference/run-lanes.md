# Running slices in lanes

`automation/supervisor/run_lanes.py` runs queued slices the way `run_next.py` does, with each slice in its own Git worktree, a **lane** ([SPEC-014](../architecture/supervised-lanes.md)). When the queue's `policy.max_lanes` is above 1, it runs **several lanes at once**. A slice that opts in with `delegation` may split its own work into [child lanes](#lane-plans-delegation-inside-a-slice) the supervisor checks and judges. It works with the **JSON queue only**.

With one lane, `run_lanes` makes the same queue writes, prints the same decision reports and exits with the same codes as `run_next` over the same queue. Only the fields that name the worktree differ (SPEC-014 invariant 6), besides the clock readings in each report's `slice_run`. `automation/tests/test_run_lanes_parity.py` checks that on a corpus of queues, from a clean `done` to a refusal. The [differences](#how-it-differs-from-run_next) below are the ones the spec asks for.

```
python automation/supervisor/run_lanes.py --queue automation/queue/slices.json --single-slice
python automation/supervisor/run_lanes.py --queue automation/queue/slices.json --max-lanes 2
python automation/supervisor/run_lanes.py --queue automation/queue/slices.json --dry-run
python automation/supervisor/run_lanes.py --queue automation/queue/slices.json --reconcile
```

The plugin's `boundroom-run-lanes` skill runs it this way from a harness: a `--dry-run` preview, then one run at the queue's own ceiling, then a report, and it stops. The [workflow guide](../workflows/boundroom.md#running-lanes-from-a-dynamic-workflow) shows a dynamic workflow calling it as one step.

## Flags

`run_lanes` takes every `run_next` flag, with the same meaning, and four more. The [settings reference](settings.md) lists them all.

| Flag | What it does |
| --- | --- |
| `--max-lanes N` | Lowers the queue's `policy.max_lanes` for this run. It can't raise it: a value above the queue's exits 78, and one below 1 exits 64. |
| `--reconcile` | Resolves the slices an interrupted run left `in_progress`, from the lane attempt records, then stops without running a slice. With `--dry-run`, it prints what it would record and changes nothing. |
| `--recover` | Recovers what a killed run left: keeps each lane's work at a checkpoint ref, puts each slice that never landed back in the queue, removes the lanes' worktrees and branches, then stops. Run `run_lanes` again to continue. With `--dry-run`, it prints what it would do and changes nothing. See [Recovering from an interrupted run](#recovering-from-an-interrupted-run). |
| `--keep-proof-files` | Keeps the proof files a landed lane made and didn't commit beside its handoff, as `<handoff>.proofs/`, instead of removing them with its worktree. See [proof files](#proof-files-once-a-lane-lands). |
| `--board`, `--kanban-board` | Refused with exit 2. Board claims can't be renewed per lane yet (SPEC-014 "Board support"). |

## How many lanes run

Each time a lane starts or ends, `run_lanes` starts as many slices as the smallest of:

- the **ceiling**: the queue's `policy.max_lanes`, 1 when absent, lowered by `--max-lanes`;
- the slices **admissible** now: eligible as `run_next` would see them, with `allowed_paths` that overlap no running lane's and no slice held before them, compared without case, since a case-insensitive file system makes `docs/A/` and `docs/a/` one directory. An entry at or under one of the policy's `supervisor_owned_paths`, such as the queue file or `automation/handoffs/`, isn't compared: the scope check fails a slice that changes one, except its own handoff, whose name is unique to the slice and attempt, so two lanes can't collide on them. A slice that lists nothing else claims nothing, not the whole repository. A slice blocked by an overlap is held and reserves its paths, so a slice later in the queue can't start on them. An `exclusive` slice waits for every running lane and then runs alone;
- what is left of the run's **autonomous budget**: `--autonomous-limit`, or the queue's `consecutive_autonomous_limit`, counts every lane started. `--single-slice` is a budget of one.

`--dry-run` prints which slices it would start, which are held and why, and the worst-case session time, then packages the first slice as `run_next --dry-run` does. The worst case is each slice's `handoff_timeout_seconds`, plus, for a slice with `delegation`, `max_children` times `child_timeout_seconds`, one revision session and, when it requires manual proofs, the manual-proof session.

A lane that stops the run, by failing, being blocked, stopping for review or being refused before its claim, closes admission. Lanes already running finish and are judged, and a `done` one is still integrated, because its verdict depends on nothing the stopped lane did (SPEC-014 decision 4). A finished lane is judged against the queue as the lanes that ended left it, with the lanes still running seen as not yet started. So a handoff may recommend a slice another lane is running, the slice `run_next` would have run next, and the run goes on. The run exits with the code of the first lane that stopped it with a code other than 0, in the order they ended, or 0.

One process does the supervising. Every lane's claim, judging, queue writes and integration run in `run_lanes`'s main thread, one at a time; only the wait for each runner happens beside them. A queue write or a merge therefore never races another lane's.

## What a lane does

1. **Before anything**, `run_lanes` refuses a run inside a supervised slice and a board, takes the run lock, and refuses to start while a slice is `in_progress` or a lane attempt record is open or unreadable. It refuses a detached `HEAD`, because a lane lands on a branch, a queue whose `max_lanes` is above 1 with no `integration_validations` (exit 78), and a Git older than 2.46, which its [push guard](#no-push-from-a-lane) needs (exit 78).
2. **Admission** picks the slices, as above. With no lane running, the first is the slice `run_next` would pick.
3. **Before the claim**, it refuses a lane worktree kept from an earlier slice, and a repository worktree with changes outside the supervisor's own paths. Then it writes the attempt record.
4. **After the claim**, it makes the lane's worktree from the branch's commit at that moment, on a branch `boundroom/lane/<slice id>/<attempt id>`, and runs the queue's `policy.lane_setup` commands in it, outside the runner's sandbox.
5. **The runner runs in the lane**, in its own process group, with the prompt, runner profile and paths `run_next` would give it in that worktree, except that it [can't push](#no-push-from-a-lane). The slice is measured, replayed and judged there by `run_next`'s own code.
6. **A `done` verdict lands**, one finished lane at a time, in the order they finish:
   - If the lane left anything uncommitted apart from its handoff, the slice fails with `lane_uncommitted_changes`.
   - If the branch hasn't moved since the lane started, it is fast-forwarded to the lane's judged head. With one lane that is always the case, and the branch ends where `run_next` would leave it, at the same commits.
   - A change someone else made to the repository's queue file while the lane ran is [reviewed](#queue-edits-during-a-run) as `run_next` reviews it.
   - If the branch is where this run's own last integration left it, `run_lanes` merges the judged head onto it with a merge commit of its own (`git merge --no-ff`), with the repository's Git identity and hooks and no trailer. It does that in a scratch worktree beside the lane's, `<attempt id>.merge`, made at the branch's head. The lane's commits keep their SHAs. A conflict fails the slice with `lane_integration_conflict`.
   - In that scratch worktree, at the merge commit, it runs the queue's `policy.lane_setup`, then its `policy.integration_validations`, each with a 30-minute limit. The validations therefore see the merge commit's tree, and nothing a runner left in its own worktree. A failure fails the slice with `lane_integration_validation`.
   - Only then is the branch fast-forwarded to the merge commit. A refused merge never touches the branch, so it is undone by not landing. The scratch worktree is removed either way, and the lane's own worktree is never touched.
   - If anything else moved the branch, such as a person's commit, the slice fails with `supervisor_error`: `run_lanes` merges only onto its own integrations. With one lane the run never moves the branch while a lane runs, so a run of one lane only fast-forwards.
   - Then the queue records `done`, the attempt record is closed, the handoff is copied to the repository's handoff directory, where `run_next` leaves it, and the lane's worktree and branch are removed, with any [proof files](#proof-files-once-a-lane-lands) it didn't commit unless `--keep-proof-files` keeps them.
7. **Any other verdict** is recorded as `run_next` records it, and the lane is kept. Its commits are also kept at a [checkpoint](#checkpoints) first.

Each report about a claimed slice carries a `lane` block naming the attempt, the worktree, its branch, whether the worktree is kept, `merge_commit`, the merge commit that landed it, or `null`, and `checkpoint`, the [checkpoint](#checkpoints) that keeps its commits, or `null`. With `--keep-proof-files`, a slice that landed also gets `kept_proof_files`, the files kept, which may be none. The decision span's `report_sha256` is the digest of the report without that block.

## No push from a lane

A lane's branch reaches the repository's branch only through `run_lanes`'s own integration, from the head it judged (SPEC-014 "A lane's workspace"). So no runner `run_lanes` starts, a lane's, a child lane's or a parent's revision session, may push with the person's credentials:

- **Its runner profile** leaves out the `Bash(git push)` allow rule and the sandbox's `git push` exception that `run_next`'s runner gets, and adds deny rules for `git push` and `git send-pack`, which win over any allow rule in Claude Code, whatever the permission mode. Its prompt ends with a "No push" section, and its "What you may run" section names `git add` and `git commit` only. `run_next`'s runner profile is unchanged. A `custom` profile is the operator's own file, which `run_lanes` doesn't rewrite.
- **Its Git configuration**, for every runner and profile, Claude Code or not: the runner's environment carries these settings at the precedence of `git -c`, after any the person's environment already carries, so they win over every configuration file. `push.default=nothing`, so a push with no refspec does nothing, even where `push.autoSetupRemote` or `push.default=current` would publish the lane's branch; `remote.pushDefault` names no remote; and `url./dev/null/boundroom-lane-no-push/.pushInsteadOf` set to the empty string rewrites every push URL, a remote's or one on the command line, to a path that can't exist. Git applies no `pushInsteadOf` rule to a remote's explicit `pushurl`, so for each remote the repository configures (read with one `git config` call when the runner starts), an empty `remote.<name>.pushurl` clears the push URLs the configuration files give (Git 2.46 or later), and a second entry names `/dev/null/boundroom-lane-no-push/<name>`. Each explicit push URL that begins no fetch URL also gets an `insteadOf` rule to a path that can't exist, which every Git applies to push URLs, so an older Git, which adds the empty entry instead of clearing the list, is closed too. A push URL that begins a remote's fetch URL is left to the first rule, since rewriting it would stop fetching, and only Git 2.46 or later clears it. So `run_lanes` refuses to start a runner on an older Git, or on one whose version `git --version` doesn't show (owner decision on #323, 2026-11-30): it checks the Git on the run's `PATH` before it claims anything, a dry run too, and exits 78 with `stop: a lane's push guard needs Git 2.46 or later`, and every lane runner's environment is checked again as it is built, which fails that slice with `supervisor_error`. Install a newer Git, for example with your system's package manager or with [mise](https://mise.jdx.dev/getting-started.html), and put it first on `PATH`; Boundroom installs nothing. `run_next` doesn't check: its runner may push by design, so the push guard isn't its. Each setting is written in Git's `'key'='value'` form, so a remote named with `=` is closed as well. A remote's fetch URL is left alone, so fetch, `ls-remote` and clone keep working. A lane's branch is made from a commit, so it has no upstream either.

What this doesn't stop, honestly: a runner that overrides the settings itself (`git -c`, or `env -u GIT_CONFIG_PARAMETERS`); a person's own `pushInsteadOf` rule, which Git prefers to the empty one, for a push to a URL given on the command line; a remote added after the runner started; `git send-pack`; and a push that isn't Git's, such as `gh api` with the person's token. Claude Code's deny rules match a command's start, so `git -C . push` isn't denied by them, only by the allowlist. Under `bounded`, none of those commands is allowed and its sandbox has no network, so the profile is the boundary. Under `edits` the runner may run its slice's `required_validations` without a sandbox, and a validation script it wrote could run any of them, so there, as for an `unbounded`, `custom` or non-Claude runner, the Git configuration is a guard against an accidental push, not a boundary. A runner that can run any command can also move a branch directly, since every worktree shares the repository's refs; `run_lanes` refuses to integrate onto a branch something else moved. Every Git transport stays on for a lane runner (no `protocol.allow=never`): a runner's own session may need to fetch or clone, for instance to run a validation that installs a Git-sourced dependency, runs pre-commit with remote hook repositories, or checks its upstream as the runner prompt asks. Boundroom's own validations and pre-commit hooks need none (its hooks are local and its dependencies come from the package index), but the guard is shared by every repository that syncs it.

Two consequences for a slice: a `required_validations` entry that runs `git push` loses its allow rule and is denied in a lane's runner session; and a validation that pushes, even to a local bare repository, as tests of sync or release tooling may, fails when the runner runs it. The guard is for runner sessions only: the commands the supervisor runs itself, its validation replay, `lane_setup` and `integration_validations`, run without it.

The lane root, where worktrees and attempt records live, is `$XDG_STATE_HOME/boundroom/lanes/<repository id>/`, or `~/.local/state/boundroom/lanes/<repository id>/`. It must be outside the repository and not reached through a symbolic link.

## Lane plans: delegation inside a slice

A slice whose queue entry has `delegation` may have its runner hand `run_lanes` a **lane plan** instead of doing the work itself (SPEC-014 "A dynamic workflow inside a slice"). The supervisor checks the plan, runs each part as a **child lane**, judges each child by the same gates as a slice, and then judges the parent as one slice. This is supervisor-controlled delegation. It works only through `run_lanes`, with the JSON queue, for a slice that opts in. `run_next` refuses a slice with `delegation` with exit 78, its dry run too, when it is the slice it would run; a queue that only holds one runs as before. `evaluate_handoff.py` rejects one, exit 1, reading `delegation` from the slice's contract at `--base-sha` only. No board runs a lane plan. Adding `delegation` to a slice is a spend change, reviewed like `max_lanes`. A queue that gives `delegation` to any slice not yet `done` must name its `integration_validations`, whatever its `max_lanes`, or `run_lanes` refuses it with exit 78: the children are each judged at their own heads, and those validations are what runs at the commit that lands.

```json
"delegation": {"max_children": 6, "max_lanes": 3, "child_timeout_seconds": 1800}
```

Under `run_lanes`, such a slice's prompt ends with a "Delegation" section that gives its limits, the plan's format and its rules, all from the reviewed queue entry. The runner may do the work itself, or write the plan into the handoff it already writes, under `lane_plan`, with the handoff's `status` `done`, and end its session. The plan's own contract is `automation/schemas/lane-plan.schema.json`:

```json
"lane_plan": {
  "children": [
    {"child_id": "lexer", "objective": "...", "allowed_paths": ["src/lexer/", "tests/lexer/"],
     "depends_on": [], "max_files_changed": 6, "required_validations": ["uv run pytest tests/lexer"]},
    {"child_id": "grammar", "objective": "...", "allowed_paths": ["src/grammar/"],
     "depends_on": ["lexer"], "max_files_changed": 4, "required_validations": []}
  ],
  "revise_after": ["lexer"]
}
```

**The plan checks.** Before any child runs, `run_lanes` checks the plan. One that breaks a rule fails the parent with `lane_plan_invalid`, and the decision report's `delegation.plan_refusal` lists every rule it broke:

- the slice has `delegation`, and the handoff carrying the plan says `done`;
- the plan is valid against `lane-plan.schema.json`. A child id is 1 to 40 letters, digits and hyphens;
- each child path is a plain relative path: letters, digits and `. _ @ + -`, single slashes, an optional trailing slash, and no `.`, `..`, `.git` or `.claude` component, in any case, wildcard, space, leading slash or prompt placeholder. It must be inside one of the parent's `allowed_paths`, by the rule the scope check uses (so `src/lexer2` isn't inside `src/lexer`), clear of every supervisor-owned path in either direction, compared without case, and must not reach a symbolic link in the parent's worktree;
- each child's `required_validations` are among the parent's, word for word. Each becomes an allow rule in the child's runner profile, so a plan can't grant a command the queue's reviewer didn't;
- together, the children name every one of the parent's `required_validations`, because the parent's final check takes its validations from its children;
- at most `max_children` children, counting any already run, and no more than the run's autonomous budget has left. A plan's children are charged to the budget when it is accepted, so `--single-slice`, a budget of one, refuses every plan;
- the children's `max_files_changed`, with the files the parent's own sessions changed, add up to no more than the parent's;
- child ids are unique, never the id of a child that already ran, and `<parent>.<child>` isn't a slice in the queue, all compared without case, since a child id names a worktree. A revised child may take the id of a child the revision dropped. Dependencies name known children and form no cycle;
- `revise_after` names children of the plan, and only a first plan may have it.

**A child lane.** Each child is a fresh runner process in its own worktree, made from the parent's lane branch at the moment the child starts, on `boundroom/lane/<parent>/<parent attempt>-<child id>`, with `lane_setup` run first. It runs as slice `<parent>.<child id>`, with a slice record built from the checked plan alone: the plan's paths, file budget and validations, the parent's title, domain, priority and `required_proof_level`, no manual proof and no `delegation`. Its runner profile comes from that record, its timeout is `child_timeout_seconds`, and its prompt is the repository's own slice prompt for that record. It writes its handoff beside its worktree, under the lane root (`<attempt>.handoff/`), not inside it, so it can't commit it: a child's handoff that landed on the parent's branch would be a stray supervisor-owned path at the parent's final check. The child's `objective` is text a model wrote: the prompt quotes it as one JSON string, ASCII only, under the parent's reviewed title and objective (its `notes`), with the line that the parent's scope and rules win over anything it says. It grants nothing: the child's runner profile is built from its record alone. As for any slice, that profile limits what the runner may do while it runs only as far as the runner profile in use does (the `bounded` profile limits edits to the allowed paths); the gates judge what it changed either way. When a child starts, `run_lanes` checks its paths again for a symbolic link, which a child that landed earlier could have committed, and fails it with `lane_plan_invalid` if one is there.

Children start by the rule slices start by, over the plan: a child's dependencies must be `done`, children with overlapping paths don't run together, a child blocked that way holds its paths, and an `exclusive` parent's children run one at a time. At most the slice's `delegation.max_lanes` children run at once, and never above the run's ceiling: a delegating parent lends its own lane slot to its children, and each child beyond the first takes another slot, which other slices then wait for.

A child is judged by `run_next`'s gates, in its worktree, against a queue holding only itself: scope, file budget, the handoff, validation replay, and the parent's proof level. A child whose handoff holds a `lane_plan` fails with `lane_plan_invalid`, because a child can't delegate. A `done` child that left changes uncommitted fails with `lane_uncommitted_changes`. A `done` child then lands on the **parent's lane branch**, never the repository's, in the parent's worktree: a fast-forward when that branch hasn't moved since the child started, otherwise a merge commit of its own (`Merge child <id> of slice <parent> from lane <attempt>`), with the child's commits keeping their SHAs. A conflict fails the child with `lane_integration_conflict`. Children are attempt evidence, not queue entries: each has an attempt record under the lane root, which names its parent's attempt, and its handoff is kept in the repository's handoff directory beside the parent's, unless it was invalid or named another slice.

**A child that fails** stops new children. The children already running finish and are judged, then the parent fails with the first failed child's reason. The reason code is the child's failure reason, or its decision, `stop_failed` or `stop_blocked`, when the gates judged it. The exit code is the child's: the runner's own code for `agent_exit_nonzero`, otherwise 2. Every worktree is kept.

**The one revision.** A plan with `revise_after` is revised once. When every child it names is `done` and no child is running, no other child starts; instead a new runner session for the parent runs in the parent's worktree, with the parent's prompt and profile and a section listing the children's verdicts so far, as JSON data. It writes the parent's handoff again, at the same path, after `run_lanes` has kept the plan it revises beside it as `<handoff>.plan-1.json`. With a `lane_plan`, its children replace the children not yet started; it is checked by the same rules, and the children already run count against `max_children` and the file budget. It may not have `revise_after`: a second revision is refused with `lane_plan_invalid`. Without a `lane_plan`, no more children run. A revision whose handoff isn't `done` ends the delegation, and the parent is judged by that handoff.

**The manual-proof session.** A delegating slice whose queue entry has `manual_proof` entries gets one more runner session for itself once every child has landed, before its final check: a fresh runner in the parent's worktree, at that final head, with the parent's prompt and lane profile (so it can't push either), the parent's `handoff_timeout_seconds`, and a "Manual proofs at the final head" section naming the proofs to make from the queue entry. Children make no manual proofs. It writes the parent's handoff again, after `run_lanes` has kept the one it replaces beside it, with `provided_proofs` and `verified_commit_sha` naming the commit it found; proofs live under `automation/proofs/<slice id>/` in the worktree, as for any slice. It commits nothing: a session that moves the lane branch fails the slice with `supervisor_error`, since its proofs are of the head the children landed. It must leave nothing uncommitted but its handoff and files Git ignores, so a repository that uses it ignores `automation/proofs/`. The proof files are evidence the final check reads in the worktree; they go when a landed slice's worktree is removed, as any lane's proof files do, unless `--keep-proof-files` keeps them ([proof files](#proof-files-once-a-lane-lands)). Before the final check, every landed child's judged head must still be on the parent's lane branch, so neither a revision session nor the manual-proof session can throw away a child's work. A handoff that isn't `done` ends the delegation and the slice is judged by it; one with a `lane_plan` fails the slice with `lane_plan_invalid`. The session is charged to the run's autonomous budget when the plan is accepted, with the children, so a plan that leaves no room for it is refused, and a dry run's worst case adds one `handoff_timeout_seconds` for it. The report's `delegation.proof_session` says whether it ran.

**The parent's final check.** When every child is `done`, the parent's steps resume and it is judged as one slice by `run_next`'s gates, in its worktree, which now holds the union of its children's commits: its allowed paths, file budget, proof level and validations. The handoff it is judged by is one the supervisor composes from what it judged, not one a runner wrote: the children's validations, the lowest proof level any child reached, the files the children and the parent's own sessions touched, and the latest session's recommendation. Its manual proofs are the manual-proof session's, below; without that session it provides none. When the parent then lands by a fast-forward, `run_lanes` first runs `policy.lane_setup` and `policy.integration_validations` at its final head, in a fresh scratch worktree, and a failure fails the slice with `lane_integration_validation`; a merge runs them at its merge commit, as for any lane. Only then is the parent integrated and marked `done`, and its children's worktrees and branches are removed with its own.

The parent's decision report gains a `delegation` block: `plans` (the first plan and the revised one), `revised`, `children` (each child's id, attempt, `queue_status`, `reason_code`, `reason`, base and head, worktree and `merge_commit`), and `plan_refusal` when the plan was refused. A slice whose runner hands over no plan gets no such block.

**No worker starts the next slice.** Only `run_lanes` admits a slice, starts a child or a revision session, judges and integrates. Every runner, child or not, runs under the run lock `run_lanes` holds and with `BOUNDROOM_SUPERVISOR_SLICE_ID` set by the runner wrapper, so `run_next` and `run_lanes` refuse to start inside it; a child can't hand over a plan of its own; and a plan's children are never queue entries.

## How it differs from `run_next`

| Situation | `run_next` | `run_lanes` |
| --- | --- | --- |
| The repository's worktree has a change inside the slice's scope before the run | runs the slice | refuses, exit 2: integration moves the branch |
| The handoff says `done` but the runner left changes uncommitted | records `done` | fails the slice with `lane_uncommitted_changes`: integration takes commits only |
| A slice fails | its commits stay on the repository's branch | its commits stay on the lane's branch, in the kept worktree, and at its [checkpoint](#checkpoints) |
| The worktree a failed slice ran in | is the repository's | is kept, and blocks the next lane until a person removes it |
| `HEAD` is detached | runs | refuses, exit 2 |
| The branch moved while the slice ran | — | merged and validated as above when another lane of the run moved it; the slice fails with `supervisor_error` when anything else did |
| Git refuses the fast-forward, or the repository left the branch | — | fails the slice with `supervisor_error` |
| Ctrl-C, `SIGTERM` or `SIGHUP` | the slice stays `in_progress` | every running lane's process group is stopped, each slice recorded `failed`, exit 130, 143 or 129. A lane whose integration had started stays `in_progress` for `--reconcile`, which can tell whether it landed, and a merge it had begun is abandoned with its scratch worktree. An error inside `run_lanes` stops the running lanes the same way before it stops the run |
| The handoff is committed, then edited again | records the verdict | fails the slice with `lane_uncommitted_changes`: the edit wouldn't land |
| A slice runs past `handoff_timeout_seconds` | its shell is killed | its whole process group is killed |
| The queue holds several slices `in_progress` | refuses: the queue breaks its integrity rules | allowed while each is an open lane attempt's, as during a run of several lanes; otherwise refused the same way |
| The handoff holds a `lane_plan` | ignores it, and judges the handoff | checks the plan and runs its children for a slice with `delegation`; fails the slice with `lane_plan_invalid` for one without, or for a plan that breaks a rule |
| The slice it would run has `delegation` | refuses, exit 78, its dry run too | runs it |
| The runner runs `git push` | as its profile allows | fails: [no push from a lane](#no-push-from-a-lane) |
| Git is older than 2.46 | runs | refuses, exit 78: the push guard needs 2.46 |
| The runner leaves proof files it didn't commit | they stay in the repository's worktree | they go with the lane's worktree once it lands, or with `--keep-proof-files` stay beside the handoff |

`evaluate_handoff.py` reads a queue with several lanes' slices `in_progress`, each with an open attempt record.

## Telemetry and status

With telemetry on, a run records `boundroom.run` (with `entry` `run_lanes`), then one `boundroom.lanes.run` span, then one `boundroom.lane` span per lane. Each lane span holds the spans `run_next` records for its slice. A child lane's span sits under its parent's, and holds the child's `boundroom.agent_session`. A delegating parent's revision session and manual-proof session each have a `boundroom.agent_session` of their own, with `purpose` `revision` or `proof`, under the parent's lane span. Every session gets the trace context and counts in `boundroom.agent_session.duration`, as a slice's does. Lane spans carry the slice, attempt, outcome, integration method and reason code, never a path: the lane root reads `<lane-root>` in every attribute. Every span and metric `run_lanes` shares with `run_next` says `entry=run_lanes`. A ceiling of one records the same spans. Telemetry stays off unless you turn it on ([SPEC-006](../architecture/agent-telemetry.md#lanes-run_lanes)).

Three metrics are added:

- `boundroom.lanes.active`: the lanes in flight **now**, by `kind` (`slice` or `child`).
- `boundroom.lanes.peak`: the **most** lanes in flight at once during the run, by `kind`.
- `boundroom.lanes.admission`: counts, by `result`, each admitted slice as its lane starts (`admitted`) and each slice held at each admission (`overlap`, `held`, `exclusive`, `ceiling` or `budget`).

**Why the current count and the peak differ.** The current count is how many lanes run at the moment it is read. The peak is the most that ran at once during the run. They differ whenever lanes start and finish at different times: two lanes that overlapped for a minute leave a peak of 2 while the current count drops back to 1, then 0. Boundroom's other metrics are collected once, when the run ends, and by then no lane runs, so a current count read only then would always be 0. So `run_lanes` exports the two lane gauges while the run lives:

- with an `otlp` destination, to the endpoint's `/v1/metrics` every 15 seconds and whenever a lane starts or ends, from a background thread that the final flush stops;
- in `file` mode, by appending their points to the metrics file each time a lane starts or ends, each line marked `"live": true`. The value changes only then, so file mode needs no timer.

The final flush then writes every metric as before, with `boundroom.lanes.active` at 0.

`operator_status.py` has a `lanes` block for the JSON queue:

- `run`: the run in progress, from the marker `run_lanes` keeps in the lane root while it runs: its id, pid, start time and the process's own start time (`process_start`: on Linux the start time in `/proc/<pid>/stat`, which a step of the clock doesn't move; elsewhere the system's own `ps -o lstart`). `in_progress` is false when the marker's pid names no process, or names one that started at another time: a pid the system gave to another process after the run was killed.
- `in_flight`: the lanes of that run running now: its slice lanes, and its child lanes not yet judged.
- `running`: that run's open attempts.
- `unreconciled`: every other open attempt, such as those a killed run left.
- `unreadable_records`: records that can't be read.
- `held`: slices a lane in flight holds back, with the reason and the slice holding each. It is empty while no lane attempt is open.
- `next_step`: `recover` when the run that left open attempts has stopped, so `run_lanes --recover` is what to run; `none` otherwise.

Each attempt has its slice, attempt id, stage (`started`, `judged`, `integrating`, `landed` or `integration_refused`), worktree and whether it still exists, and branch, with its child lanes under it. The status reads the attempt records and the marker, places the lane root with read-only `git`, and reads when the marker's process started. It takes no lock and writes nothing. With lanes running, it loads the queue as `run_lanes` does, so several slices `in_progress` aren't a broken queue. `evaluate_handoff.py` still reports such a queue as failing its integrity check.

## Queue fields

These are optional. A queue without them runs as before, under `run_next` and `run_lanes` alike.

| Field | Where | What it does |
| --- | --- | --- |
| `max_lanes` | `policy` | The most lanes `run_lanes` may run at once, 1 to 8, 1 when absent. Raising it above 1 is a reviewed change to the queue, and needs `integration_validations`. |
| `lane_setup` | `policy` | Commands run in a fresh lane worktree before its runner starts, such as installing dependencies. A failing command fails the slice with `supervisor_error` before the runner starts, and so does a command that leaves files Git doesn't ignore: the judged tree must be the tree that lands, so ignore what setup makes. |
| `integration_validations` | `policy` | Commands run at a lane's merge commit, in a fresh worktree that `lane_setup` provisioned, before its slice is marked `done`. Required when `max_lanes` is above 1. A fast-forward runs none, because its tree is the one the lane was judged on. They run outside the runner's sandbox, one lane at a time, but possibly while other lanes' runners run: a validation that needs a fixed port or another shared resource needs its slices marked `exclusive`, or `max_lanes` kept at 1. |
| `exclusive` | each slice | `true` runs the slice in a lane alone, for resources the path overlap rule can't see, such as a fixed port. A delegating slice's children then run one at a time. |
| `delegation` | each slice | `{"max_children", "max_lanes", "child_timeout_seconds"}`: the slice's runner may hand `run_lanes` a [lane plan](#lane-plans-delegation-inside-a-slice) of at most `max_children` children (1 to 16, a revision's included), at most `max_lanes` running at once (1 to 8, never above the run's ceiling), each with that timeout. Absent, a lane plan fails the slice with `lane_plan_invalid`. `run_next` refuses the slice, exit 78, and `evaluate_handoff.py` rejects it, exit 1, from its contract at `--base-sha`. With `manual_proof`, the slice gets a [manual-proof session](#lane-plans-delegation-inside-a-slice) after its children. |

**Paths in the queue are the repository's** (owner decision on #323, 2026-11-30). A slice's `allowed_paths` and the policy's `supervisor_owned_paths` are relative to the repository's root, and Git reports every changed path that way, in whichever worktree a lane runs, each at its own absolute path. So an entry that names a place outside the repository can never be in a slice's scope, and the schema refuses it when the queue or a Kanban overlay loads, under `run_next`, `run_lanes` and `evaluate_handoff.py`, naming each entry: an absolute path (`/`, `/x`), a home-anchored one (`~`, `~/x`), or one that climbs out with `..` (`../x`, `a/../../x`). Before this, such an entry matched no path, so an owned one owned nothing, while the runner profile handed it to Claude Code, which reads `/x`, `//x` and `~/x` as places outside the repository.

The handoff gains one optional field, `lane_plan`, which only `run_lanes` reads, for a slice with `delegation`. The handoff schema accepts any object there, so a plan that breaks `lane-plan.schema.json` fails as `lane_plan_invalid`. `run_next`, which runs no plan, judges the handoff of a slice without `delegation` as if it weren't there.

## Queue edits during a run

**Someone else's change to the queue file while a slice runs** (owner decision on #323). The slice's own diff may never touch the queue file: committed, it is out of scope. A change to the working-tree queue file made outside the slice's commits, such as a person adding a slice, is allowed and recorded in the decision report's `queue_edits.notes`, unless it changes what the slice's verdict depends on: the queue's `version` or `policy`, the running slice's own entry as the claim wrote it (its contract and its status), or the status of a slice it depends on. Such a change is listed in `queue_edits.protected`, and the queue file then counts as a path the slice changed outside its scope, so the slice ends `stop_failed`. That protected set is kept small on purpose: the slice is judged against the policy and its entry as the claim wrote them, so no other change can alter its verdict. The supervisor's own status writes merge onto the edited queue rather than overwrite it, keeping every noted change; what a protected change touched is put back as the claim left it, so the next run never reads it.

**Whether the run goes on** (owner decision on #323, 2026-11-30). A change that doesn't change the run is noted, and the run goes on, selecting and admitting further slices, under `run_next` and `run_lanes` alike. A change that does change the run resets it: the slice's verdict is kept, but where the run would go on it stops for review (`stop_for_review`, its reason naming the change), no other slice starts in that run, and the next run reads the edited queue fresh. A change resets the run when it:

- adds, removes or changes a slice the run could still select or that holds a lane: one that is `queued` or `in_progress` before or after the change, a new queued slice included;
- adds, removes or changes a slice that such a slice depends on, by either entry;
- changes the queue's `version` or `policy`, which also fails the running slice;
- adds or removes any slice, even a `done` one, or gives the slices a new order: order breaks ties between slices of one priority, and a slice's place in the queue decides which earlier handoff the next slice's prompt quotes;
- leaves a file that isn't a valid queue, by its schema or its integrity rules.

Anything else, such as a note on a `done` slice that no queued slice depends on, or a `failed` slice's entry, can't change which slice starts next or how it is judged. This is the line between a person's routine edit and one a runner could use to start work: a runner can make any edit a person can, and no worker may chain work (AGENTS.md), so an edit that could steer the run never steers this run. A change to the running slice's protected set still fails that slice, since the supervisor can't tell a person's edit from the runner's. Every change in the run counts, one undone before it was read included. When a change between slices resets the run, `run_next` stops before selecting the next slice, and `run_lanes` admits no more lanes, with the line `stop: the queue file was changed outside the supervisor during this run in a way that changes what it could start next`, followed by what changed; that run exits 0. A change that lands as a slice is being claimed still sends the slice back to `queued`, unrun, and stops the run with exit 2, whatever it changed. Lanes are judged by the queue's policy as the run started. Under `run_lanes`, the queue file is the repository's, outside every lane's worktree, and is reviewed the same way; a lane's own copy of it is the runner's, like any file in its worktree.

**What the validation replay writes.** The supervisor measures a slice's changes before it replays its validations (`make architecture`, `git diff --check`) in the same worktree. A file the replay itself creates or changes, such as a lock file or a cache Git doesn't ignore, is never counted as the slice's: `run_next` never sees it, and a lane's or a child lane's clean-end check leaves it out, since integration takes commits only. A file the runner left uncommitted still fails a lane with `lane_uncommitted_changes`.

## Checkpoints

Before anything that didn't land can be lost, `run_lanes` keeps its commits at a ref of their own, `refs/boundroom/checkpoints/<run_id>/<slice_id>`, at the head of the lane's worktree. It does that for a lane whose slice ends `failed` or `blocked`, by its handoff, by a gate or under the supervisor (an integration conflict or a failed integration validation included); for a child lane that didn't land, under `<parent>.<child id>`; for each lane an interrupt stops; and for each attempt `--reconcile` doesn't mark `done`, with its child lanes. The ref is made new, never moved: an existing ref at that name, symbolic or not, is refused with a warning, so a runner can't have the supervisor move a branch through it. A lane that landed, or made no commit since its base, gets none. The ref and the commit are recorded in the attempt record's `checkpoint` (`{"ref", "commit"}`), in the decision report's `lane.checkpoint`, in a child's entry in `delegation.children`, and in the reconcile report's `checkpoints`. `run_next` makes none: its commits stay on the repository's branch. The run id is the attempt record's `run_id`, and the `checkpoint` blocks name the whole ref.

The ref is an ordinary Git ref, not a branch, so no push sends it by default. With it, a person can remove the kept worktree and its branch, as the refusal to start asks, and lose no commit:

```
git for-each-ref refs/boundroom/checkpoints/                          # every checkpoint
git log --oneline <base_sha>..refs/boundroom/checkpoints/<run_id>/<slice_id>   # what the lane committed
git switch -c resume/<slice_id> refs/boundroom/checkpoints/<run_id>/<slice_id>  # carry on from it
git update-ref -d refs/boundroom/checkpoints/<run_id>/<slice_id>      # once it is no longer needed
```

To run the slice again from that work, land it on the branch through a reviewed change, or reset the slice to `queued` and start the next run from a branch that holds it. Nothing removes a checkpoint for you.

## Proof files once a lane lands

A slice's manual proofs are files under `automation/proofs/<slice id>/` in its lane's worktree. Committed ones land with the slice's commits. The others, which a repository that makes proofs without committing them ignores, are evidence the final check reads in the worktree (owner decision on #323, 2026-11-30):

- **By default they are deleted once no longer needed:** when a slice lands, after the final check has read them (it hashes each proof that counts and compares it with the handoff's `sha256`), the queue has recorded `done`, and the handoff, which names each proof's path and `sha256`, has been copied to the repository's handoff directory. They go when the lane's worktree is removed. A lane that doesn't land keeps its worktree, and its proof files with it, for a person.
- **`--keep-proof-files` keeps them beside the handoff instead**, as `<handoff>.proofs/`, the files at their paths under `automation/proofs/<slice id>/`, before the worktree is removed; a delegating slice's manual-proof session's files too. The decision report's `lane.kept_proof_files` lists them. Only regular files Git doesn't track are copied, never through a symbolic link, and nothing already there is overwritten.
- **Kept only where no later run sees them as a change.** Nothing is written in the lane's worktree. Beside a handoff in the repository, a file is kept only under a supervisor-owned path, which `run_lanes`' start check and every scope check allow, or where Git ignores it, as the example queue's `automation/handoffs/` is both. Anywhere else it would make the next `run_lanes` refuse the repository's worktree, so it goes with the worktree, with a `warning:` line naming it. Beside a handoff outside the repository, a `--handoff-dir` elsewhere, every file is kept.

`run_next` runs in the repository's own worktree, so its proof files stay where the runner wrote them, as before.

## Recovering from an interrupted run

A run that dies, for example by `kill -9`, can leave several slices `in_progress` and their attempt records open. `run_lanes` then refuses to start and says to reconcile, and `run_next` refuses the queue. `run_lanes --reconcile` marks a slice `done` only when its record shows the supervisor's own `done` verdict and that judged head is already on the branch, and removes its worktree. A merge that started and was never recorded as finished is not `done`, and the scratch worktree it left is removed. Every other `in_progress` slice becomes `failed` with `supervisor_error`, and its worktree is kept. The JSON report lists each slice it resolved, the worktrees it removed and any it had to keep.

A child lane's record never decides its slice. Only the parent's own record holds the supervisor's final-check verdict, so a delegating parent becomes `done` only when that record shows the final check's `done` on a judged head that is already on the branch; a child's head, which lands only on the parent's lane branch, never counts. Reconcile closes each child's record with its parent's outcome, and removes a reconciled `done` parent's children's worktrees with its own. An interrupt stops the children's runners and a revision session with the lanes', records the parent `failed`, closes its children's records, and keeps every worktree.

### Recovering a killed run, and continuing

`run_lanes --recover` is reconcile for a run that was killed, when you want its slices run again rather than failed. It reuses reconcile's decisions and adds four things:

1. **It stops the runners the killed run left.** Each runner leads its own process group, so a `kill -9` of the controller leaves it running. Every lane records its runner's process group and start time in its attempt record (`runner`), and `--recover` stops each one still alive (`SIGTERM`, then `SIGKILL` after 10 seconds) before it keeps anything, so nothing writes into a lane after its checkpoint. The report lists them under `recover.stopped_runners`.
2. **It keeps each lane's work.** For every open attempt, apart from a slice that landed and its children judged `done`, it points `refs/boundroom/checkpoints/<run_id>/<slice_id>` at the lane's work: the worktree's head, plus anything it left uncommitted, committed on top from a temporary index without touching the worktree, and the lane branch's head as a second parent when the worktree had left it. A child lane's ref is `<run_id>/<parent_slice_id>.<child_id>`. Files Git ignores aren't kept. The attempt record gains a `checkpoint` field, `{"ref", "commit"}`. A lane with no commit and nothing uncommitted gets no ref. Every ref is checked before any is written, and a ref that already names another commit is never moved: the recovery stops with exit 2 instead.
3. **It puts slices back in the queue.** A slice reconcile is sure never landed goes back to `queued` instead of `failed`: one never judged, or judged `done` when Git says its judged head isn't on the branch. Its records close as `queued` with the reason code `lane_recovered`, and that reason names each checkpoint. Everything else keeps reconcile's outcome: a slice that landed becomes `done`, and a slice whose verdict was never written, whose records are in doubt, or whose landing Git can't tell becomes `failed`, its reason saying the worktree was removed and where its work is kept.
4. **It removes the lanes.** Every recovered attempt's handoff is copied beside `run_next`'s as `<name>.recovered.json`, evidence that no later step takes for the slice's handoff; then its worktree and lane branch are removed, as are any scratch merge worktrees. The run marker goes too. A lane is removed only when its checkpoint holds the branch's head, and only when the worktree is still exactly the checkpoint's tree, so nothing written after the checkpoint is lost. If one can't be removed, the report lists it under `kept_worktrees` with why, and `run_lanes` refuses to start until you deal with it. A recovery stopped midway, after closing the records, is finished by running `--recover` again: it removes the lanes an earlier recovery closed.

Then run `run_lanes` to continue. The continued run starts each requeued slice afresh from the branch. The checkpoint holds the earlier attempt's work for a person to read or cherry-pick: `git log refs/boundroom/checkpoints/<run_id>/<slice_id>`. Delete a ref when you are done with it.

`--recover` refuses with exit 2 while the run marker names a run that still lives, judged by the pid and the process's start time, and takes the run lock as any run does. `--recover --dry-run` prints the plan, the runners it would stop and the refs it would write, naming each lane branch's head and, with `uncommitted`, whether a real run would commit more on top, and changes nothing. `operator_status.py` says `next_step: recover` when it sees a stopped run's attempts.

## Owner decisions on #323 (2026-11-30)

The owner answered the four questions #323 left open:

1. **Absolute owned entries.** Refused when they don't belong to the slice's scope, and none can: scope is repository-relative and every lane runs at another absolute path. The schema refuses every entry outside the repository, in `supervisor_owned_paths` and `allowed_paths` alike ([paths in the queue](#queue-fields)).
2. **Proof files after a lane's worktree is removed.** Deleted once no longer needed, by default, and the user can keep them: `--keep-proof-files` ([proof files](#proof-files-once-a-lane-lands)).
3. **The noted queue-edit stop.** The run goes on past an edit that doesn't change it; an edit that does resets it ([queue edits](#queue-edits-during-a-run)).
4. **Push from Git older than 2.46.** Install a newer Git with a package manager; `run_lanes` refuses an older one, exit 78 ([no push from a lane](#no-push-from-a-lane)).

## Exit codes

See [exit codes](exit-codes.md#automationsupervisorrun_lanespy).

## Cost

Each lane adds, to what `run_next` does for a slice: a `git worktree add` and, for a landed slice, a `git worktree remove` and a branch deletion; the `lane_setup` commands; a fast-forward; a few `git` calls to check the worktree and the branch; one more read of the queue file, to judge against; and a few small attempt-record writes, each flushed to disk. A lane that lands by a merge adds a scratch `git worktree add` and removal, the merge, and the `lane_setup` commands and `integration_validations` there, which can cost as much as a test run. The start check lists the attempt records, which a lane root keeps as evidence, so it grows with the number of attempts. `run_next` gains no work.

A slice that delegates adds, for each child: a `git worktree add` from the parent's lane branch and, once the parent lands, its removal; the `lane_setup` commands; the child's runner; its judging, with the slice's validation replay; a fast-forward or merge in the parent's worktree; a context bundle built again from the queue; and a few attempt-record writes. The parent adds a read of its handoff after its session, a check for symbolic links along each planned path, at most one revision session, and, when it lands by a fast-forward, a scratch worktree with `lane_setup` and `integration_validations` at its final head. Every finished lane's handoff is also read once more, to look for a lane plan. All of it grows with the number of children, which `max_children` caps at 16, not with the queue's size.

No push from a lane costs one `git remote` call per runner session, to list the remotes whose push URLs it replaces; its profile is built from the same settings, and its environment gains one variable. The Git version check adds one `git --version` call per run, before anything is claimed, and one per runner session.

A queue edit during a run is reviewed by a pure function over the queue before and after each change the store noticed, including a schema check of the edited queue; the loop that selects or admits slices reviews every change of the run again each time, so its cost grows with the number of outside changes and the queue's size. `--keep-proof-files` adds, per landed lane, one `git ls-files` call, at most one `git check-ignore` call, and a copy of each proof file it keeps; without it, nothing.

A run also writes and removes one small run marker in the lane root, and reads its own start time once. Each runner start also reads the runner's start time and rewrites its attempt record, a small durable write. With telemetry on, each lane adds one span, a child's two, and a revision or manual-proof session one, and each admission and lane start or end a metric point or two. In `file` mode each lane start or end also appends the two lane gauges' points to the metrics file. In `otlp` mode a background thread sends those two gauges every 15 seconds and on each change, a small HTTP request each, until the final flush. With telemetry off they cost a function call each. `operator_status.py` reads every attempt record in the lane root, checks whether each open attempt's worktree exists, and runs `ps` once for the marker's process, so its cost grows with the attempts the lane root keeps. `--recover` runs a few `git` commands per open attempt: a temporary-index commit, a ref, and a worktree and branch removal, which checks the worktree's tree once more. Each temporary index starts from the worktree's own, so only changed files are hashed again; the work grows with the attempts the killed run left and the files they changed.
