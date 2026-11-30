# Changelog

What changed in each Boundroom release, newest first. A pull request that changes what a consumer sees adds a line under **Unreleased**. The release pull request moves those lines under a new heading with the version and its date, below an empty **Unreleased**, and `release.yml` publishes the section as the release notes. The [upgrade guide](docs/workflows/upgrading.md) says how to move between releases, and the [compatibility policy](docs/reference/compatibility.md) says what each kind of release may change.

Headings are `## <version> (<YYYY-MM-DD>)`, and `Tools/changelog_section.py` reads them.

## Unreleased

### Added

- `automation/examples/demo_reject.py` (`make demo-reject` in Boundroom) shows the supervisor rejecting a slice from its git diff, whatever the handoff claims, with no agent and no API key. It builds a temporary repository with one slice scoped to `docs/workflows/`, commits a scripted change to three files including `README.md`, and runs `evaluate_handoff.py --dry-run` on a handoff that claims one. It also says what the supervisor doesn't check: it doesn't compare the handoff's `files_touched` with the diff. A consumer's sync copies it into `automation/examples/` once, as a template that later syncs don't update, and `uv run python automation/examples/demo_reject.py` runs it against the consumer's synced supervisor without changing the checkout. Because that copy stays put while the supervisor moves, the demo first checks that the copied schemas still accept its queue and handoff and that `evaluate_handoff.py --help` lists the flags it passes; if not, it exits 2 and says the demo is older than the synced supervisor. Exit 1 means only that the supervisor decided something else; any failure of the demo itself exits 2.
- `automation/supervisor/lane_recovery.py` (SPEC-014 RA-LANE-004) keeps a lane attempt's record, and recovers from a run that died. Each attempt gets one record under the lane root, written atomically before the runner starts and updated when the supervisor judges the slice, when integration starts and ends, and when the queue's status is written. Reconcile marks an `in_progress` slice `done` only when its record shows the supervisor's own `done` verdict and that judged head is already on the integration branch, and marks every other one `failed` with `supervisor_error`, keeping its worktree. It also refuses a start while an attempt is unreconciled, refuses a board, and on Ctrl-C or `SIGTERM` stops every lane runner by process group and records its slice as failed. Nothing calls it yet: `run_next` is unchanged, and RA-LANE-005's `run_lanes` will.
- `automation/supervisor/run_lanes.py` (SPEC-014 RA-LANE-005) runs queued slices as `run_next` does, each in its own Git worktree, one lane at a time, with the JSON queue only. It takes every `run_next` flag, plus `--max-lanes`, which can lower the queue's ceiling but never raise it, and `--reconcile`, which resolves what an interrupted run left `in_progress`. It writes the lane's attempt record before the claim, runs the queue's `lane_setup` commands in the new worktree, runs the runner there in its own process group, judges the slice with `run_next`'s own code, fast-forwards a `done` slice onto the repository's branch and removes its worktree, and keeps the worktree of any other. On Ctrl-C, `SIGTERM` or `SIGHUP` it stops the runner and records its slice as failed. With one lane its queue writes, decision reports and exit codes are `run_next`'s, apart from the fields that name the worktree: a test runs both over the same queues and compares them. It refuses what `run_next` would run in a few cases, listed in the [reference](docs/reference/run-lanes.md): a change in the repository's worktree inside the slice's scope, a detached `HEAD`, a kept lane worktree, and a `done` slice that left changes uncommitted, which fails with the new reason `lane_uncommitted_changes`. Reports about a claimed slice gain a `lane` block. Several lanes at once, merges and the integration validations come with RA-LANE-006.
- `run_lanes` (SPEC-014 RA-LANE-006) runs several lanes at once when the queue's `policy.max_lanes` is above 1: as many as the ceiling, the slices admissible beside the running lanes (no overlapping paths, an `exclusive` slice alone) and the run's autonomous budget allow. Finished lanes are integrated one at a time, in the order they finish. A lane whose branch hasn't moved is fast-forwarded, as before. A lane whose branch another lane of the run moved is merged with a merge commit the supervisor makes in a scratch worktree, the lane's own commits keeping their SHAs, and `policy.lane_setup` and `policy.integration_validations` run there at that merge commit before the branch moves to it. A branch that anything else moved, such as a person's commit, is still refused with `supervisor_error`. Two new failure reasons come with it: `lane_integration_conflict` when the merge conflicts, and `lane_integration_validation` when a validation fails; in both cases the branch stays where it was. A queue whose `max_lanes` is above 1 and whose `integration_validations` is empty is refused, exit 78. A `done` lane that finishes after another lane stopped the run is still integrated. Ctrl-C, `SIGTERM` and `SIGHUP` stop every running lane and record each slice as failed, and a merge in progress is abandoned; an error inside `run_lanes` stops the running lanes too. A finished lane is judged with the lanes still running seen as not yet started, so its handoff may recommend a slice another lane is running. The queue may now hold several slices `in_progress` when each belongs to an open lane attempt; `run_next` still refuses such a queue, and still refuses to start while any slice is `in_progress`. The report's `lane` block gains `merge_commit`. With a ceiling of 1, `run_lanes` behaves as before.
- The queue schema gains optional `policy.max_lanes` (1 to 8, 1 when absent), `policy.lane_setup`, `policy.integration_validations` and a per-slice `exclusive` (SPEC-014). A queue without them is unchanged, and `run_next` ignores them.
- Lane plans (SPEC-014 RA-LANE-007): supervisor-controlled delegation inside one slice, through `run_lanes` only, with the JSON queue. A slice opts in with a new optional `delegation` (`max_children`, `max_lanes`, `child_timeout_seconds`); its runner may then write a `lane_plan`, a new optional handoff field, whose contract is the new `automation/schemas/lane-plan.schema.json`. Before any child runs, `run_lanes` checks the plan, and one that breaks a rule fails the slice with the new reason `lane_plan_invalid`: each child's paths must be plain, inside the slice's and clear of supervisor-owned paths, its validations among the slice's, the children within `max_children`, the run's budget and the slice's file budget, and their dependencies known and acyclic. Each child then runs as a child lane, a fresh runner in its own worktree with permissions from the checked plan only and its model-written objective quoted as data, is judged by the slice gates, and lands on the slice's lane branch. When every child is done, the slice is judged as one, on the union of its children's commits, with the integration validations at its final head, before it lands. A child that fails fails the slice with its reason; a plan may be revised once, between children, by a new session for the slice. Children are attempt evidence, not queue entries: their attempt records have a format of their own, `--reconcile` closes them with their slice and never marks a slice `done` on a child's head, and an interrupt stops their runners. The decision report gains a `delegation` block for a slice that handed over a plan. A queue that gives `delegation` to a slice not yet `done` must name its `integration_validations`, or `run_lanes` refuses it, exit 78. `run_next` and `evaluate_handoff.py` refuse a slice with `delegation` (see Fixed), and for any other slice their outputs don't change. No queue enables `delegation` yet: doing so is a spend change a person approves.
- The plugin gains a sixth skill, `boundroom-run-lanes` (SPEC-014 RA-LANE-008). In a repository whose synced copy has `run_lanes.py`, it previews the run with `--dry-run`, runs `run_lanes` once, and reports each lane's decision, the held slices, how each finished lane was integrated (a fast-forward, a merge, a conflict or a failed integration validation), the exit code and anything left for `--reconcile`. Then it stops. One run can start several slices, up to the queue's `consecutive_autonomous_limit`, and the skill tells the user that number and the lane ceiling first, and passes `--single-slice` when they ask for one slice. It passes `--max-lanes` only to lower the queue's ceiling when the user gives a number, never `--autonomous-limit` or a board flag, never edits the queue, and runs `--reconcile` only after the user says yes. Without a synced `run_lanes.py` it stops, with no fallback. Like every skill, it is guidance; `run_lanes` and its gates are the enforcement. The [workflow guide](docs/workflows/boundroom.md#running-lanes-from-a-dynamic-workflow) gains a recipe for a dynamic workflow, such as a Claude Code Workflow script, that calls `run_lanes` as one step and reads its decision reports, and the rules it must keep: it doesn't pick slices, start runners, raise the ceiling, run again by itself, push or merge. The plugin's description now names the lane run too. The skill reaches an installed plugin only with the next plugin release.
- Lane telemetry and lanes in the operator status (SPEC-014 RA-LANE-009). With telemetry on, a `run_lanes` run records a `boundroom.lanes.run` span holding one `boundroom.lane` span per lane, and each lane span holds the spans `run_next` records for its slice. A child lane's span sits under its parent's lane span and holds the child's `boundroom.agent_session`; a delegating parent's revision and manual-proof sessions get their own, marked `purpose: revision` or `purpose: proof`. A lane span carries the slice and attempt ids, the lane kind, its outcome, its integration (`fast_forward`, `merge` or `none`) and how that ended, and a reason code when it failed. It carries no path, prompt or message: the lane root reads `<lane-root>` in every attribute of the run. Three metrics join the catalogue, by `kind` (`slice` or `child`) for the first two, with the unit `{lane}`: `boundroom.lanes.active`, the lanes in flight now, and `boundroom.lanes.peak`, the most in flight at once; and `boundroom.lanes.admission`, a counter by `result` of each admitted slice as its lane starts (`admitted`) and of each slice held at each admission (`overlap`, `held`, `exclusive`, `ceiling` or `budget`). The current count and the peak differ whenever lanes start and finish at different times, and a current count read only when the run ends is always 0, so `run_lanes` exports the two lane gauges while it runs: in `otlp` mode every 15 seconds and on each change, in `file` mode on each change, as metrics-file lines with `"live": true`. Every other metric is still collected once, at the end. Every session `run_lanes` runs, a child's and a revision's included, gets the trace context and a `boundroom.agent_session.duration` point. The `entry` label gains `run_lanes`, which a `run_lanes` run records on every span and metric it shares with `run_next`. `run_next`'s own spans and metrics don't change. The example dashboard gains a Lanes row, and its sample three `run_lanes` runs. `operator_status.py` gains a `lanes` block for the JSON queue: the run in progress and how many lanes it runs now, its lanes with their worktrees and stages, attempts a stopped run left unreconciled, unreadable attempt records, slices a lane in flight holds back, and `next_step: recover` when a killed run left attempts. It reads the lane root without writing or taking a lock, and no longer reports a queue with several lanes' slices `in_progress` as unreadable. To tell a live run from a killed one, `run_lanes` keeps a run marker, `.run.json`, in its lane root while it runs, with its pid and its process's start time (`/proc` on Linux, the system's own `ps` elsewhere), so a pid the system gave to another process reads as dead. Telemetry stays off by default.
- `run_lanes --recover` (SPEC-014 RA-LANE-009) recovers a killed run through reconcile's own decisions. It first stops any runner the killed controller left running, from the process group each lane now records in its attempt record (`runner`). It keeps each open attempt's work, the lane branch's commits plus anything left uncommitted, at `refs/boundroom/checkpoints/<run_id>/<slice_id>` (`<parent>.<child>` for a child lane), and records it in the attempt record's new optional `checkpoint` field. It puts each slice reconcile is sure never landed back to `queued`, its records closed with the reason code `lane_recovered` naming the checkpoints, and gives every other slice reconcile's outcome. Then it removes the lanes' worktrees and branches, once their checkpoints hold them and nothing changed since, and the run marker, and stops: `run_lanes` then continues. A recovery stopped midway is finished by running it again. A recovered attempt's handoff is kept as `<name>.recovered.json`. It refuses with exit 2 while the marker names a live run, and with exit 64 beside `--reconcile`. `--recover --dry-run` changes nothing.
- Effectiveness benchmark lanes F and G (SPEC-014 RA-LANE-010), opt-in with `lanes --lanes ... F G`; a run that names no lanes still runs A–E and writes what it wrote before. Each starts with one planning session that gets lane B's prompt with a `delegation` and hands over a lane plan in its handoff; the plan is checked by the live plan checks before any child runs. F runs the children as parallel lanes, G one after another, admitted by the pure `lane_admission` rule, each in its own workspace under the run directory, judged on its exit, scope, file budget and a clean landing, with what the workspace's `.gitignore` ignores left out as live. The benchmark reuses `run_lanes`' pure decisions but never imports or runs it and never takes the live run lock. Each cell's `run.json` gains `strategy.delegation`: the outcome, whether the plan was valid and why not, each child's verdict, the children held back by an overlap, the true wall time apart from the summed session time, and the session time granted within lane B's wall-clock ceiling. `lane-comparison.json` and `.md` add a delegation summary per lane and the comparisons `F - B`, `G - B` and `F - G`. An invalid plan is a recorded outcome of the treatment, not a crash; a failure of the harness's own makes the cell treatment-invalid (`harness_error`). `lanes` refuses `--cleanroom` with F or G until each child gets its own sandbox witness. The error for an unknown lane now lists F and G.

### Changed

- The benchmark's `lanes` reads the commit once, when the experiment starts, and records it in every cell's `run.json` and on the experiment's trace span. It used to run `git rev-parse` for each cell, so a commit made during a long run changed the `repo_automation_sha` of the cells after it. The cell clock, the environment fingerprint and the commit, and the clock that times each phase, can now be passed in, so the benchmark's tests check provenance and phase budgets exactly. Nothing else in `run.json`, `lane-comparison.json` or the `lanes` command changes.

### Fixed

- A handoff that lists the supervisor's own queue write in `dirty_paths_outside_scope` no longer fails its slice. Claiming a slice rewrites `automation/queue/slices.json`, so a runner that reported everything `git status` showed outside its scope, as `base.md` asks, had a correct, in-scope slice recorded as `failed` with "Files changed outside the slice's allowed_paths were detected." The supervisor now judges the reported paths by the same scope rule as `files_touched`: the queue file as the claim wrote it, the run's own handoff and the slice's allowed paths are dropped, and anything else, including another slice's handoff, still fails the slice. Found in the Track R pilot (SPEC-012).
- A slice that changes a supervisor-owned path is out of scope wherever that path is, under `run_next`, `run_lanes` (lanes and child lanes alike) and `evaluate_handoff.py`. The scope check used to skip every supervisor-owned path and look again only under the owned entry that held the run's handoff (`stray_owned_paths`), so a slice could commit, or leave changed, the queue file or anything under an owned directory without the handoff, and pass; two lanes with disjoint paths could also conflict there. Now the only exceptions are the run's own handoff and, for `run_next`, the queue file as its own claim wrote it, uncommitted: a runner that edits the queue again fails the slice. An owned path is out of scope even inside the slice's `allowed_paths`, as the settings reference has always said ("Files no slice may change"); ownership ignores case and `..` steps, and an owned entry `a/*` owns all of `a`, as `a/**` does. An owned path already dirty before the run, such as a queue file an earlier verdict left uncommitted, is judged by its contents: the supervisor takes its SHA-256 before the runner starts and again after, and a change is the run's. Git's path listings now use `-z` and `--no-renames`, so a name Git would quote, or the far side of a rename, can't slip past the check. **What changes for existing queues:** a slice whose commits include the queue file, such as a runner that ran `git add -A` or `git commit -a` after the claim, or whose changes include any other owned path, now ends `stop_failed` with that path in `dirty_paths_outside_scope`; so does a slice during which the queue's policy, the slice's own entry or a dependency's status was changed outside its commits; a handoff naming an owned path in `files_touched` fails the same way; a queue with an owned entry that names the whole repository (`.`, `./`, `**` or `/**`) is refused when it loads, since no slice could then change anything; and `evaluate_handoff.py` rejects a `--base-sha`..`--head-sha` diff that changes an owned path, exit 1. A runner's edit to the queue stays in the working tree, uncommitted, for a person to read. `run_lanes` admission now compares `allowed_paths` without case, so `docs/A/` and `docs/a/` don't run together. The example queue's slices, `make demo-reject` and `run_next`'s outputs for every slice that stays in scope are unchanged. `policy.scope_violations` replaces `policy.stray_owned_paths`. This narrows a gate under the compatibility policy's security exception.
- A change someone else makes to the queue file while a slice runs, such as a person adding a slice, is allowed under `run_next` and `run_lanes`, and recorded in the decision report's new `queue_edits` block (`notes`); the run then stops for review instead of going on (`stop_for_review`). A change to what the slice's verdict depends on, the queue's `version` or `policy`, the slice's own entry as the claim wrote it, or a dependency's status, is listed in `queue_edits.protected` and fails the slice, with the queue file in `dirty_paths_outside_scope`. The slice's own commits may never touch the queue file. The supervisor's status writes merge onto the edited queue instead of overwriting it; what a protected change touched is put back as the claim left it. Once the queue file changed outside the supervisor, no other slice starts in the run, and a change that lands as a slice is claimed sends it back to `queued`, unrun, with exit 2. Lanes are judged by the queue's policy as the run started. `evaluate_handoff.py` without `--dry-run` takes the run lock, so its queue write never races a run's (exit 78 while a run holds it). A file the supervisor's own validation replay writes, such as a lock file, no longer fails a lane or a child lane with `lane_uncommitted_changes`: the slice is measured before the replay.
- `run_next` refuses a slice with `delegation`, exit 78, a dry run too, and `evaluate_handoff.py` rejects one, exit 1. Its runner may hand over a lane plan instead of finished work, and only `run_lanes` runs a plan's children and judges the slice by them; either command would have judged the planning handoff as the work. `run_next` refuses when it selects such a slice, so a queue that only holds one runs as before, and slices judged earlier in the run keep their verdicts. `evaluate_handoff.py` reads `delegation` from the slice's contract at `--base-sha` alone, as it reads every other contract field: fixed before the work, so the candidate can't rewrite it. The working-tree queue doesn't decide it, a head that adds or removes `delegation` is rejected as contract drift, and a slice with no contract at `--base-sha` is rejected as before ("has no contract at base SHA").
- `evaluate_handoff.py` reads the queue while `run_lanes` runs several lanes: a slice `in_progress` with an open lane attempt record no longer fails the queue's integrity check, as `run_lanes` and `operator_status.py` read it.
- No runner `run_lanes` starts can push (SPEC-014 "A lane's workspace"): a lane's, a child lane's or a revision session's. Its runner profile leaves out the `git push` allow rule and the sandbox's `git push` exception and denies `git push` and `git send-pack`, its prompt says not to push, and every lane runner, whatever its profile or harness, gets Git settings at `git -c` precedence that make a push fail: `push.default=nothing`, a `remote.pushDefault` that names no remote, and a `pushInsteadOf` rule that rewrites every push URL to a path that can't exist. For each remote the repository configures, an explicit `pushurl`, which no `pushInsteadOf` rule reaches, is cleared and replaced (Git 2.46 or later) and, unless it begins a fetch URL, rewritten by an `insteadOf` rule every Git applies. Fetch, `ls-remote` and clone keep working, since a runner may need them, for a Git-sourced dependency or remote pre-commit hooks. `run_next`'s runner profile is byte for byte unchanged. The reference lists what this doesn't stop.
- `run_lanes` keeps the commits of every lane that doesn't land at a checkpoint ref, `refs/boundroom/checkpoints/<run_id>/<slice_id>`, before anything can lose them: a lane that ends `failed` or `blocked`, a child lane that didn't land (`<parent>.<child id>`), a lane an interrupt stops, and an attempt `--reconcile` fails. The ref and commit are in the attempt record's new `checkpoint` field (a record without it reads as having none), in the decision report's `lane.checkpoint`, in each child's entry in `delegation.children` and in the reconcile report's new `checkpoints`, which covers child lanes too. A checkpoint ref is made new, never moved, and never through a symbolic ref. The commands the supervisor runs itself, its validation replay, `lane_setup` and `integration_validations`, run without the runner's no-push settings, so a validation that pushes passes there; the run-lanes reference says how to inspect and resume from a checkpoint.
- A delegating slice that requires manual proofs gets one more runner session for itself once every child has landed: it runs in the slice's lane worktree, at that final head, with the lane's no-push profile, to make the proofs, and its handoff's `provided_proofs` and `verified_commit_sha` go to the slice's final check, which checks them as for any slice. What it commits is judged with the children's work, by the same scope and file budget. It is charged to the run's autonomous budget with the plan's children, so a plan that leaves no room for it is refused with `lane_plan_invalid`, and it adds one `handoff_timeout_seconds` to the dry run's worst case. A proof session that writes a `lane_plan` fails the slice with `lane_plan_invalid`, and one that moves the lane branch fails it with `supervisor_error`: it commits nothing, so a repository that uses it ignores `automation/proofs/`. Every landed child's head must still be on the lane branch at the final check. The decision report's `delegation` block gains `proof_session`. Before this, such a slice always failed its final check, since no session ran at the final head to make a proof.
- The benchmark no longer follows a symlink or hard link an agent session left in what the harness copies or reads outside the session's sandbox: the judge's `verdict.json` and session reports, and a lane's phase artifacts. A session steered by text planted in a submission could have had the harness copy a file it couldn't read, such as a key, into the run directory. A symlinked, hard-linked or oversized verdict now fails as `verdict_not_a_regular_file`, and the judge refuses a submission that unpacks past 256 MiB or holds more than 20,000 members (`submission_too_large`) before extracting it. What a copy leaves out (a symlink, hard link, special file, or a directory nested past 64 levels) is listed with its reason in a `refused.json` beside it, and file modes and times are kept. A copy that runs out of file descriptors or recursion is recorded as that cell's error (`judge_record_unreadable` for the judge) instead of stopping the run. This restricts behavior under the compatibility policy's security exception.

## 0.5.3 (2026-11-23)

### Added

- The benchmark's `lanes --judge` stops repeating once the code is good enough. `--repeats` becomes a ceiling. After each round, from `--min-repeats` on, the run stops when every cell passes ProgramBench's tests (`--judge-pass-fraction`, default 0.95) and an LLM judge's review of its source (`--judge-min-score`, default 7 of 10). All lanes stop together, so the comparison stays balanced. The judge runs through the lanes' own agent command, so it is Claude Code, Codex or Hermes as they are, and it isn't told which lane it is judging. It is asked only where its answer can stop the run: from `--min-repeats` on, before the last round, and once every cell of the round has passed the tests. `--judge` needs `--eval`, and isn't available with `--cleanroom` yet (#286).

### Fixed

- `run_next` renders the runner's prompt before it claims a slice, and `--dry-run` renders it too. A prompt it can't render, such as a consumer's `slice.md` that still names a placeholder a release renamed (the sync never replaces an existing one), an `automation/runner-rules.md` it can't use (any `runner_rules_*` stop), or a missing prompt fragment (`prompt_fragment_unreadable`), now stops the run with exit 2 and leaves the slice queued. Before, each run claimed a slice and marked it `failed`, and a dry run passed (#281).
- `evaluate_handoff` accepts a handoff the runner committed in its own commit, as `run_next` has since v0.5.2: when the `--head-sha` commit changes only the handoff, its `verified_commit_sha` may name the commit before. Before this, such a slice could never be closed (#284).

## 0.5.2 (2026-11-20)

### Fixed

- `telemetry.py`'s imports of the optional telemetry packages (`logfire`, `opentelemetry`) are marked for pyright, so a consumer that type-checks the synced code without the `telemetry` extra no longer gets 10 `reportMissingImports` errors. A test keeps every such import marked (#277).
- A bounded runner may `git add` its own handoff, not only edit it, so a consumer that tracks handoffs can leave the handoff directory out of a slice's `allowed_paths`. Left out, any other file a run writes there fails the slice: by v0.5.1's stray-file check when the queue owns the directory, and by the scope check otherwise (#277).
- A run's own handoff is never out of scope, so a consumer can leave the handoff directory out of `allowed_paths` without owning it (#278).
- A slice with a manual proof passes when the runner commits its handoff after the proof. The supervisor accepts a proof for the parent of a last commit that changed only the handoff, in `run_next` and `evaluate_handoff` alike (#278).
- A handoff written outside the repository (`--handoff-dir` elsewhere) can be written under the bounded profile. Its rule was `Edit(/abs/path)`, which Claude Code reads as relative to the settings file; it is now `Edit(//abs/path)`, and such a handoff gets no `git add` rule (#279).

## 0.5.1 (2026-11-19)

### Fixed

- In a consumer, `service.version` is now the Boundroom commit the consumer's lock pins, or `unknown` without a lock or when its `commit` isn't a full SHA. It was the consumer's own `pyproject.toml` version, or the consumer's git commit when that had none (#268).
- A bounded runner can write its handoff when the queue owns the handoff directory, as the example queue's `automation/handoffs/` does. The directory's deny rule beat the handoff's allow rule, so every slice under the default profile ended with no handoff. Files already in that directory stay denied one by one, and the supervisor fails a slice that writes any other file under it, such as another slice's handoff, in `run_next` and `evaluate_handoff` alike. That applies to every runner and profile, as a restriction under the compatibility policy's security exception: a runner should write only its handoff there. The check skips a slice's own `allowed_paths`, so a queue that lists the handoff directory there keeps no protection until it drops that entry (#271).
- `REPO_AUTOMATION_CLAUDE_PERMISSION_MODE` set alone overrides the runner profile again, as `BOUNDROOM_CLAUDE_PERMISSION_MODE` does, until v0.6.0 (#271).
- Two exit codes typed `Optional[int]` in `run_next.py` and `evaluate_handoff.py`, which a consumer running pyright reported as errors (#271).
- The README and workflow guide describe the Claude runner's permissions under the runner profile, not `bypassPermissions` (#271).
- Links in synced documents to files a consumer doesn't get now point to GitHub, and a test keeps them that way (#271).

## 0.5.0 (2026-11-18)

### Added

- `CODE_OF_CONDUCT.md`: the Contributor Covenant 2.1, with how to report a problem (#264).
- Telemetry metrics from one catalogue with bounded labels, standard resource attributes, error status on failed spans, a telemetry block in operator status, and `BOUNDROOM_OFFLINE`, which stops every network call Boundroom makes (#240).
- An example Grafana dashboard for the metric catalogue, in `automation/examples/telemetry/`, with sample data and the queries a Prometheus-compatible backend needs. Duration histograms are exported with explicit buckets from 1 second to 2 hours, so any such backend stores them as classic histograms (#261).
- A repository's own runner rules in `automation/runner-rules.md`, which the sync never writes and the supervisor adds to every runner prompt (#241).
- Signed build provenance for each release archive, checked with `gh attestation verify` (#244).
- A signed CycloneDX SBOM with each release, listing Boundroom's dependencies and extras at their locked versions, and attested against the archive. `Tools/check_plugin_version.py` now also requires `pyproject.toml` to declare the tag's version, and CI refuses a `uv.lock` that no longer matches `pyproject.toml` (#262).
- CodeQL analysis of the Python code and the workflows, on pull requests, pushes to `main` and weekly. It reports to code scanning and isn't a required check (#263).
- The compatibility and deprecation policy (#243) and this changelog (#245).
- A support matrix in the README. CI now also tests Python 3.13 and 3.14, and macOS (#246).
- Optional components in the sync manifest. A consumer can leave out the effectiveness benchmark with `Tools/boundroom-sync.sh --omit benchmark`. That removes what an earlier sync left of it, and the consumer's synced tests still pass. Pass the flag to every `--check`, `--sync` and `--status` (#260).
- Operator docs: an architecture overview, a security model, a reference of every exit code, failure reason and decision, and a troubleshooting guide. A test fails if a command can exit with a code the reference doesn't list (#255).

### Changed

- The shipped runner prompt names no consumer. A consumer that wants the new `base.md` moves its own layer rules into `automation/runner-rules.md` first (#241).
- The sync writes only under `automation/` and `docs/workflows/`, and to `THIRD-PARTY-NOTICES.md` and its own scripts. That replaces a list of one consumer's paths (#242).
- Telemetry's service name is `boundroom`, and a sync drift check marks its run span as an error (#240).
- pydantic, the one required dependency, is now 2.14.3 (#249).

### Deprecated

- Each `REPO_AUTOMATION_*` variable and `OWLORY_CODEX_BIN` now prints a warning naming its replacement. They stop working in v0.6.0, as do the `REPO_AUTOMATION_SUPERVISOR_*` and `OWLORY_SUPERVISOR_*` names the supervisor sets for its runner (#242).
- The manifest key `allow_owlory_specific` no longer opts out of anything, and v0.6.0 refuses it (#242).

### Removed

- Discord and Slack support, and the knowledge-loop specs SPEC-003 and SPEC-007 (#238).

### Fixed

- OTLP settings from the operator's shell (`OTEL_EXPORTER_OTLP_*`: headers, certificate, compression) no longer reach the configured telemetry endpoint. Set headers with `BOUNDROOM_TELEMETRY_HEADERS` (#240).
- An error after `run_next.py` claims a slice, up to and including the write of its verdict, now marks the slice `failed` with reason `git_error` or `supervisor_error` and prints a failure report. Before, a Git failure, an error while replaying validations or judging the handoff, or a failed verdict write left the slice `in_progress` and the next run refused to start. If the queue or board refuses the failure too, the report says the slice is still `in_progress` (#256).
- A handoff that isn't valid JSON or can't be read fails the claimed slice as `handoff_invalid`. A bad handoff left in `automation/handoffs/` no longer stops every later run before it claims a slice (#258).

## 0.4.0 (2026-11-13)

### Changed

- A Claude Code runner starts in the `bounded` profile by default: `dontAsk`, the slice's own allowlist, and a sandbox that fails closed (#229). The upgrade guide lists three ways to keep the old behavior.

### Added

- Telemetry, off unless chosen: traces of supervised runs, syncs and benchmark lanes, passed on to the runner, with file or OTLP export (#205, #215, #222, #223, #224, #226).
- Settings you can read: the registry, resolution with sources, `settings_view.py`, the generated settings reference, the `boundroom-settings` skill, and `userConfig` options (#203, #206, #210, #211, #212, #230).
- Claude runner profiles and the nested-run guard (#209).
- Read-only reports: `operator_status.py` (#233), `Tools/boundroom-sync.sh --status` (#232) and `handoff_summary.py` (#220). `run_next.py` records the slice's base and head commits and can append reports to `--report-file` (#221).
- The knowledge-loop service for Discord and Slack (#207, #208, #213, #214, #216, #217, #225, #227, #231). It was removed after this release (#238).

### Fixed

- What the RA-SET-009 and RA-TEL-007 canaries found in the bounded runner and telemetry (#234).

## 0.3.0 (2026-11-12)

### Changed

- The product is Boundroom (SPEC-005). The plugin is `boundroom@boundroom`, the variables are `BOUNDROOM_*`, the sync script is `Tools/boundroom-sync.sh` and the repository is `raelldottin/boundroom`. The old names keep working, and a moved plugin needs an uninstall and reinstall (#194, #195).

## 0.2.5 (2026-11-10)

### Added

- A Kanban board that works with any parent agent: the `BoardBackend` interface, a local board with no Hermes dependency, and `run_next.py` taking slices from it (#182, #183, #184).
- CIS and SOC 2 change controls (#192).

### Fixed

- The supervisor checks what a slice committed, not only what it left uncommitted (#186).

## 0.2.4 (2026-11-03)

### Changed

- The plugin's sync skill may merge a consumer's sync pull request only after the consumer owner approves it.

## 0.2.3 (2026-11-03)

### Fixed

- Synced tests are isolated from the consumer's agent harness.

## 0.2.2 (2026-11-02)

### Fixed

- The pyright errors consumers reported in synced files.

## 0.2.1 (2026-11-02)

### Changed

- The plugin's sync skill updates the consumer's lock pin in the same commit, after the consumer owner agrees, and the evaluate-handoff skill closes only queued slices.

## 0.2.0 (2026-11-02)

### Added

- One plugin for Claude Code, Codex and Hermes (SPEC-002), and a release check that every plugin manifest declares the tag's version.
- Kanban support: a read-only projection of the JSON queue, write-back through `hermes kanban`, and `run_next.py` taking slices from a board (#110).
- The Hindsight memory adapter, memory recall in each context bundle, and Hindsight snapshots for the Swarm Wiki, with its compiler pinned.
- Coverage measured over the full suite, failing below 88% (#139).

### Changed

- Licensed under GPL-2.0-only.

### Removed

- CodSpeed (#135).

## 0.1.0 (2026-10-20)

### Added

- The first tagged release of the reusable automation: the supervisor, the context builder, the schemas, the prompts and the consumer sync tool, published as `repo-automation-v0.1.0.tar.gz` with its SHA-256 checksum.
