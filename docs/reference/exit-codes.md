# Exit codes and errors

Every exit code the supervisor, its helper commands and the sync tool use, what each one means, and what to do. Scripts should branch on these codes and on the JSON reports, not on message text. The [compatibility policy](compatibility.md) says a code never gets a new meaning, even in a minor release.

`automation/tests/test_operator_docs.py` reads each command's source and fails if it can exit with a code this page doesn't list, if this page lists a code it can't exit with, or if a command-line entry point has no section here.

The tables of reason codes, decisions, prompt errors and refusals are generated from Boundroom's vocabulary, `automation/vocabulary/terms.json`, which the [glossary](glossary.md) lists in full. Edit a row there, then run `uv run python -m automation.vocabulary.generate`. `automation/tests/test_vocabulary.py` fails when the code can emit a code the vocabulary doesn't define, when the vocabulary defines one nothing emits, or when a code's exit code or queue status disagrees with the code.

## How to read a stop

**A slice that fails its checks is not a non-zero exit.** When `run_next.py` judges a slice, it records the verdict in the decision report and in the queue, then exits 0. That includes `stop_failed`, `stop_blocked` and `stop_for_review`. Read the decision report's `decision` and `reason` to learn what happened to the slice. A non-zero exit means the supervisor refused to start, or could not judge the slice at all.

Some codes come from [sysexits.h](https://man.freebsd.org/cgi/man.cgi?query=sysexits): 64 is a usage error, 66 a missing input, 69 a missing program, 73 an output that can't be created, and 78 a configuration that refuses the run.

Two codes come from Python itself, for every Python command here:

- **2** when the command line is wrong. `argparse` prints the usage and exits 2 before the command does anything.
- **1** with a traceback when the command meets an error it doesn't handle. That is a bug; report it with the traceback.

## `automation/supervisor/run_next.py`

Selects, claims, runs and judges slices.

| Code | Meaning | What to do |
| --- | --- | --- |
| 0 | The run ended at a stop. It printed a decision report for each slice it judged, whatever the verdict. Also: nothing was eligible, or `--dry-run`. | Read the last decision report's `decision` and `reason`. |
| 2 | Refused before claiming the next slice: a slice already `in_progress`, a dirty path outside the next slice's scope, no agent command, a missing or invalid queue, not a Git repository, a context bundle its configuration refuses, such as a memory recall the grant doesn't allow, a board inside the repository, a `--report-file` inside the repository, a prompt it can't render (see [prompt errors](#prompt-and-rules-errors)), or flags that go together given alone. **Or** the selected slice's last two attempts reported `failed` alike and nothing has changed since (`stop: repeated failure`; see [repeated failures](troubleshooting.md#a-slice-that-fails-the-same-way-again)). **Or** the queue file changed outside the supervisor as the slice was claimed: it is `queued` again and nothing ran. **Or** a claimed slice failed under the supervisor, and the queue now shows it `failed` with a failure report: see [failure reasons](#failure-reasons). That covers any error from the claim until the verdict is recorded: Git failing while the supervisor measures the slice (`git_error`), and anything else, including a failed write of the verdict to the queue or board (`supervisor_error`). If the queue or board refuses the failure too, the report's `queue_status` is `in_progress`. | Without a failure report, read the `stop:` line and its `hint:`, if any. For `stop: repeated failure`, fix the cause or the slice's contract, or pass `--allow-repeat-failure`. With one, read its `reason`. See [troubleshooting](troubleshooting.md), and for a report whose `queue_status` is `in_progress`, [a slice stuck in progress](troubleshooting.md#a-slice-stuck-in-progress). |
| 64 | `--single-slice` was given with `--autonomous-limit`, and nothing was claimed. **Or** the agent command exited 64: see the last row. | Pass one or the other. For the agent's 64, see [`run_agent.sh`](#automationsupervisorrun_agentsh). |
| 78 | Refused before claiming anything, by configuration: a run inside a supervised slice, another run holding the run lock, a runner profile the environment doesn't allow, or telemetry that is required but can't be turned on. Nothing in the queue changed. **Or** the slice it selected has `delegation`, whose runner may hand over a lane plan that only `run_lanes.py` runs and judges; a `--dry-run` is refused too, and in a run of several slices, those judged earlier keep their verdicts. A queue that only holds a delegating slice runs until that slice is selected. **Or** the agent command exited 78: see the last row. | Read the `stop:` line. For a delegating slice, run it with [`run_lanes.py`](run-lanes.md), or remove `delegation` in a reviewed change. For the agent's 78, see [`run_agent.sh`](#automationsupervisorrun_agentsh). |
| Any other | The agent command exited with this code. The slice is marked `failed` with reason `agent_exit_nonzero`, or `agent_timeout` for 124. With the shipped wrapper, the code is one of [`run_agent.sh`'s](#automationsupervisorrun_agentsh). | Read the agent's output above the failure report. |

**64 and 78 have two sources.** `run_next.py` uses them for its own refusals, and passes them through when the agent command exits with them, which `run_agent.sh` does. A printed failure report tells them apart. With one, a slice was claimed and is now `failed`. With only a `stop:` line, nothing was claimed.

**Earlier slices keep their verdicts.** In a run of several slices, any exit, 0 or not, leaves the slices judged earlier in the same run as their decision reports say.

A slice that runs past the policy's `handoff_timeout_seconds` is stopped by the supervisor, marked `failed` with reason `supervisor_error`, and the run exits 2. Exit 124 means the agent command timed itself out, for example under `timeout(1)`.

### Failure reasons

When a claimed slice fails under the supervisor, the failure report's `reason` says why, and the trace's decision span carries one of these codes.

<!-- vocabulary:begin failure-reason -->

| Reason code | Meaning |
| --- | --- |
| `agent_exit_nonzero` | The agent command exited with a code other than 0 or 124. |
| `agent_timeout` | The agent command exited 124. |
| `runner_waited_for_quiet_machine` | With --quiet-wait-limit, the runner's session only waited for the machine to quiet down (sleeping or polling the load, with almost no CPU) for that long, was started once more, and only waited again. |
| `supervisor_error` | The supervisor failed while running or judging the slice: the handoff timeout passed, the command could not start, or any other error before the verdict was recorded, such as one in the validation replay, in the judgement of the handoff, or in writing the verdict to the queue or board. |
| `handoff_missing` | The agent exited 0 but wrote no handoff at the expected path. |
| `handoff_invalid` | The handoff can't be read, isn't valid JSON, or doesn't match the handoff schema. |
| `handoff_slice_mismatch` | The handoff names a different slice from the one in progress. |
| `handoff_dir_tampered` | A file a later run would read as a handoff appeared or changed in a handoff directory beside the session's own handoff, such as another slice's handoff, while the session ran: by its runner, by a runner beside it, or, when found before a session starts, by a process a runner left behind, a person or a tool. Each such file is renamed to `<name>.rejected-<handoff>`, kept as evidence and never read as a handoff. Under `run_lanes`, every session that ran at the same time fails too, since which runner wrote it can't be told, and so does a child lane or a parent's revision or manual-proof session that never started because such a file was found before it, or because the run found earlier what it couldn't rename or list. |
| `git_error` | Git failed while the supervisor measured the slice after the session: listing dirty paths, listing the slice's commits or reading HEAD. Or HEAD no longer descends from the commit the slice started at. |

<!-- vocabulary:end failure-reason -->

### Decisions

Every judged slice gets one decision in its decision report. Only `continue` lets the run go on to the next slice.

<!-- vocabulary:begin decision -->

| Decision | Queue status | Meaning |
| --- | --- | --- |
| `continue` | `done` | The slice passed, and the next eligible slice may start in this run. |
| `stop` | `done` | The slice passed, and no eligible slice remains. |
| `stop_for_review` | `done` | The slice passed, but policy refused to continue: the autonomous limit was reached, the handoff recommended a slice that isn't the next eligible one, or someone else changed the queue file while the slice ran in a way that changes what the run could start next (the report's `queue_edits.notes`, and its reason). A person reviews. A change that alters nothing the run could start is only noted. |
| `stop_blocked` | `blocked` | The handoff reported `blocked`. |
| `stop_failed` | `failed` | The handoff reported `failed`, or the supervisor rejected it: a required validation missing or failed, a replay that failed, a path outside scope, or too many files changed. A path outside scope is one outside the slice's `allowed_paths`, or any supervisor-owned path, even inside them, apart from the slice's own handoff and an uncommitted change to the queue file that leaves what the slice's verdict depends on alone (its `queue_edits.protected` is empty; see [queue edits during a run](run-lanes.md#queue-edits-during-a-run)). |

<!-- vocabulary:end decision -->

### Prompt and rules errors

These stop `run_next` with exit 2 before it claims a slice, so the slice stays queued and no agent starts. `--dry-run` stops the same way. The message is `stop: ` and then the code.

<!-- vocabulary:begin prompt-error -->

| Code | Meaning |
| --- | --- |
| `runner_rules_symlink` | `automation/runner-rules.md` is a symbolic link. |
| `runner_rules_not_file` | `automation/runner-rules.md` exists but isn't a regular file. |
| `runner_rules_unreadable` | `automation/runner-rules.md` exists but can't be read, for example for lack of permission. |
| `runner_rules_too_large` | `automation/runner-rules.md` is larger than 32 KiB. |
| `runner_rules_not_utf8` | `automation/runner-rules.md` isn't UTF-8. |
| `unknown_prompt_placeholder` | A prompt fragment uses a `__PLACEHOLDER__` the supervisor doesn't fill. |
| `prompt_fragment_unreadable` | `automation/prompts/base.md` or `automation/prompts/slice.md` is missing, can't be read, or isn't UTF-8. |

<!-- vocabulary:end prompt-error -->

## `automation/supervisor/run_lanes.py`

Runs slices as `run_next.py` does, each in its own lane worktree, several at once when the queue allows it ([SPEC-014](../architecture/supervised-lanes.md), [reference](run-lanes.md)). Its codes mean what `run_next.py`'s mean, plus the refusals and the interrupt below. With several lanes, the run exits with the code of the first lane that stopped it with a code other than 0, in the order the lanes ended, or 0.

| Code | Meaning | What to do |
| --- | --- | --- |
| 0 | As `run_next.py`: the run ended at a stop, nothing was eligible, or `--dry-run`. **Or** `--reconcile` resolved the slices an interrupted run left `in_progress`, or with `--dry-run` printed what it would record. **Or** `--recover` kept a killed run's work at checkpoint refs, put the slices that never landed back in the queue and removed its lanes, or with `--dry-run` printed what it would do. | Read the last report. For `--reconcile`, read its `reconcile.slices`. For `--recover`, read `recover.checkpoints`, `recover.slices` and `kept_worktrees`, then run `run_lanes` to continue. |
| 2 | As `run_next.py`'s 2, refused before claiming or a claimed slice failed under the supervisor. Also refused before anything is claimed: `--board` or `--kanban-board`, an attempt record still open or unreadable, a slice already `in_progress` (with a hint to run `--reconcile`), a lane worktree still kept from an earlier slice, a detached `HEAD`, a change in the repository's worktree outside the supervisor's own paths (even inside the slice's scope), or a lane root inside the repository or reached through a symbolic link. Also, the queue file changed outside the supervisor as a slice was claimed: the slice is `queued` again and nothing ran. **Or** `--recover` refused because the run marker names a run that still lives, by its pid and its process's start time, or Git refused a checkpoint ref. A claimed slice can also fail for a lane's own reasons: see [lane failure reasons](#lane-failure-reasons). | As `run_next.py`. For an open record or an `in_progress` slice that a killed run left, run `run_lanes.py --recover` to keep its work and run its slice again, or `--reconcile` to record it as failed. For a kept worktree, recover its work, then `git worktree remove` it and delete its branch. For a live run, wait for it to end. |
| 64 | As `run_next.py`'s 64. **Or** `--max-lanes` was below 1. **Or** `--reconcile` and `--recover` were both given. Nothing was claimed. | Pass a ceiling of 1 or more. Pass one of `--reconcile` and `--recover`: `--recover` reconciles too. |
| 78 | As `run_next.py`'s 78. **Or** `--max-lanes` was above the queue's `policy.max_lanes`: a flag may lower the ceiling, never raise it. **Or** the queue's `policy.max_lanes` is above 1 and its `policy.integration_validations` is empty, even with `--max-lanes 1`. **Or** a slice in the queue not yet `done` has `delegation` and `policy.integration_validations` is empty, whatever `max_lanes` is. **Or** the Git a runner would run is older than 2.46, or its version can't be read, so a lane's push guard can't close every push URL (a dry run too). Nothing was claimed. | Raise `max_lanes` in the queue through a reviewed change, or drop the flag. For the second, name the validations to run at a merge commit, such as the test suite, or set `max_lanes` back to 1. For the third, name those validations, or remove `delegation`. For the fourth, install Git 2.46 or later, for example with your system's package manager or with [mise](https://mise.jdx.dev/getting-started.html), and put it first on `PATH`. |
| 130 | Ctrl-C stopped the run. Every running lane's runner was stopped by process group, with one shared grace period, each slice recorded as `failed` with `supervisor_error`, and each worktree kept; a `stop:` line for each says what the queue records. If a lane's integration had started, its slice stays `in_progress` instead, and a merge it had begun is aborted. A `SIGTERM` or `SIGHUP` does the same and exits 128 plus the signal's number: 143 or 129. | Read the kept worktree, then remove it. If the slice is still `in_progress`, run `--recover` or `--reconcile`. |
| Any other | As `run_next.py`: the agent command exited with this code. | As `run_next.py`. |

### Lane failure reasons

A claimed slice fails with one of `run_next.py`'s [failure reasons](#failure-reasons), or with one of these, which only a lane records. A failing `lane_setup` command fails with `supervisor_error`, and so does an integration Git refuses for another reason: the repository moved off the branch, a fast-forward Git refuses, a merge that fails without a conflict (such as no commit identity), or a branch that something other than the run's own integrations moved while the lane ran, such as a person's commit.

<!-- vocabulary:begin lane-failure-reason -->

| Reason code | Meaning |
| --- | --- |
| `lane_uncommitted_changes` | The handoff said `done` and passed every check, but the lane's worktree had changes its runner didn't commit, apart from an untracked handoff. Integration takes commits, so they would be dropped. `run_next.py` records such a slice `done`. |
| `lane_integration_conflict` | Another lane of the run landed while this one ran, and merging this lane's judged head onto the branch conflicts. Nothing was merged: the branch is where it was, and the kept worktree is back on its own branch. The reason lists the conflicting paths. |
| `lane_integration_validation` | The lane's merge commit was made, but one of the queue's `policy.integration_validations` failed at it, timed out or couldn't start. The merge is undone: the branch never moved to it. The reason names the command and ends with the end of its output. For a [delegating slice](run-lanes.md#lane-plans-delegation-inside-a-slice) that lands by a fast-forward, the validations run at its final head instead, and the branch isn't moved. |
| `lane_plan_invalid` | The slice's runner handed `run_lanes` a lane plan that breaks a plan rule: the slice has no `delegation`, the handoff isn't `done`, the plan breaks `lane-plan.schema.json`, a child path is unsafe, outside the slice's paths or on a supervisor-owned path, a child names a validation the slice doesn't, the children leave one of the slice's validations unrun, or exceed `max_children`, the run's budget or the file budget, or a dependency is unknown or circular. No child ran, and the report's `delegation.plan_refusal` lists each rule broken. Also: a revised plan that asks for a second revision, a child lane whose handoff holds a lane plan of its own, and a child whose paths reach a symbolic link when it starts. |

<!-- vocabulary:end lane-failure-reason -->

A delegating slice whose child lane fails fails too, with that child's reason code: one of the reasons above, or, when the gates judged the child failed or blocked, its decision, `stop_failed` or `stop_blocked`. The run exits with the child's code: the agent's own for `agent_exit_nonzero`, otherwise 2. A slice whose plan was refused exits 2, like any slice that fails under the supervisor. When every child is `done`, the slice's final check is a judged verdict, as `run_next` reports one: exit 0 whatever it says.

## `automation/supervisor/run_agent.sh`

The shipped agent command. It chooses the runner, checks its inputs, then hands over to the runner, whose exit code it returns.

| Code | Meaning | What to do |
| --- | --- | --- |
| 0 | `--help`, or the runner exited 0. | |
| 1 | `--sandbox-probe` ran and a probe call failed. | Read the probe's JSON lines. |
| 64 | An unknown argument, a missing launch argument, a `BOUNDROOM_AGENT_RUNNER` other than `auto`, `codex`, `claude` or `hermes`, an unknown `BOUNDROOM_HERMES_TRANSPORT`, a `BOUNDROOM_HERMES_MAX_TURNS` that isn't a positive integer or is set without the `stream-json` transport, or a `BOUNDROOM_CLAUDE_RUNNER_MAX_TURNS` that isn't a positive integer of at most 100000. | Fix the value the message names. |
| 66 | The repository root isn't a Git checkout, or the prompt or context file is missing. | Run it from `run_next.py`, which creates both. |
| 69 | The runner's command isn't installed, or a Hermes configuration file or interpreter is missing. | Install the runner, or set `BOUNDROOM_CODEX_BIN`, `BOUNDROOM_CLAUDE_BIN` or `BOUNDROOM_HERMES_BIN`. |
| 73 | The handoff file already exists, and the wrapper won't overwrite it. | Move the old handoff away; each run gets a new name. |
| 78 | The requested runner contradicts the agent harness the run was started from, a headless run left the runner as `auto`, a cleanroom workspace path contains a colon, or `--sandbox-probe` has no sandbox image. | See [runner selection](../workflows/boundroom.md#agent-runner-selection). |
| Any other | The runner's own exit code. | Read the runner's output. |

## `Tools/boundroom-sync.sh`

The manifest-owned sync, check and status tool.

| Code | Meaning | What to do |
| --- | --- | --- |
| 0 | `--sync` finished; `--check` found the target current; `--status` found nothing that needs attention. | |
| 1 | `--check` found drift, including a missing target, or `--status` found something that needs attention. Nothing was written. | Read the listed issues. |
| 2 | Refused, with `boundroom-sync: error:` and the reason, before writing anything: any [import protection](../workflows/boundroom.md#import-protections), an invalid manifest, a source that fails its quality gate, or a missing runtime dependency. Also a wrong command line. | Read the error. The consumer is unchanged. |

## `automation/supervisor/evaluate_handoff.py`

Judges a handoff for a slice finished outside `run_next.py` and prints the report. It changes the queue only without `--dry-run`.

| Code | Meaning | What to do |
| --- | --- | --- |
| 0 | The slice's queue status is `done`. | |
| 1 | The slice's queue status is `blocked` or `failed`, and the report was printed. A handoff that reports `blocked` or `failed` is rejected with that queue status, as `run_next.py` records it, and only a `done` handoff can be accepted. **Or**, with a traceback and no report, the command couldn't read an input, such as a missing or invalid handoff or queue, and reached no verdict. A rejected slice whose contract at `--base-sha` has `delegation` is one: its handoff may be a lane plan, which only `run_lanes.py` judges. | With a report, read its `decision` and `reason`. With a traceback, fix the input it names. |
| 78 | Refused: run without `--dry-run` inside a supervised slice, or telemetry is required but can't be turned on. **Or** run without `--dry-run` while another supervised run holds the run lock, since a write to the queue then waits for no one. | Run again once `run_next.py` or `run_lanes.py` has finished. |

### Evaluation decisions

The report's `decision` is one of these.

<!-- vocabulary:begin evaluation-decision -->

| Decision | Queue status | Meaning |
| --- | --- | --- |
| `accept` | `done` | The handoff reported `done` and the historical handoff evaluation passed all checks. Without `--dry-run`, the slice's queue status becomes `done`. Only a `done` handoff can be accepted. |
| `reject` | `blocked` or `failed` | The handoff reported `blocked` or `failed`, and is rejected with that queue status, as `run_next.py` records it. Or a gate rejected a `done` handoff, with queue status `failed`: a path outside the slice's `allowed_paths` at `--base-sha`, too many changed files, a missing or failed validation or replay, or a missing manual proof or proof level. The report's `reason` names the rejection. |

<!-- vocabulary:end evaluation-decision -->

## `automation/supervisor/operator_status.py`

Reports what the supervisor would do next. Writes nothing.

| Code | Meaning | What to do |
| --- | --- | --- |
| 0 | Printed the report. | |
| 1 | Printed the report, but couldn't read the queue, the board or Git, so it is incomplete. | Read the report's refusals. |

### Refusals

Each entry in the report's `refusals` has one of these codes and a message. The three that leave the report incomplete make the command exit 1, whatever other refusals it lists; the others leave its exit code at 0.

<!-- vocabulary:begin refusal-code -->

| Code | Exit code | Meaning |
| --- | --- | --- |
| `queue_unreadable` | 1 | The queue couldn't be loaded, so the report is incomplete. |
| `board_inside_repository` |  | The board directory is inside the repository. Keep boards outside it. |
| `board_unreadable` | 1 | The board couldn't be read, so the report is incomplete. |
| `git_unavailable` | 1 | Git couldn't be run in the repository, so the report is incomplete. |
| `active_slice` |  | The queue already has an `in_progress` slice, so `run_next.py` would refuse to start. |
| `no_eligible_slice` |  | No queued slice is eligible: none is `queued` with its dependencies `done`. |
| `dirty_outside_scope` |  | The repository is dirty outside the next slice's `allowed_paths`, so `run_next.py` would refuse to claim it. |
| `no_agent_command` |  | No agent command template is configured. Pass `--agent-cmd` or set `policy.agent_command_template`. |

<!-- vocabulary:end refusal-code -->

## `automation/supervisor/handoff_summary.py`

Prints a review summary of a handoff and, optionally, the supervisor's report.

| Code | Meaning | What to do |
| --- | --- | --- |
| 0 | Printed the summary. | |
| 2 | An input is unreadable or malformed. | Check the paths, and that `--report` holds one JSON object. |

## `automation/supervisor/settings_view.py`

Shows each setting, its value and where the value came from.

| Code | Meaning | What to do |
| --- | --- | --- |
| 0 | Printed the view, or wrote or checked the settings reference page. | |
| 1 | `--docs --check` found the settings reference page out of date. | Run `settings_view.py --docs`. |
| 64 | `--explain` named a setting that doesn't exist. | `--all` lists them. |

## `automation/supervisor/local_board.py`

The local Kanban board tool.

| Code | Meaning | What to do |
| --- | --- | --- |
| 0 | The command finished. | |
| 2 | The board refused the command, for example a task that isn't in the state the command needs, or a link that would make a cycle. | Read the `stop:` line. |
| 78 | A command that changes the board was run inside a supervised slice. | Only `list`, `show` and `snapshot` run there. |

## `automation/supervisor/kanban_projection.py`

Projects a board snapshot into the queue's shape.

| Code | Meaning | What to do |
| --- | --- | --- |
| 0 | Printed the projection. | |
| 1 | The overlay, the snapshot or the shadow queue is invalid. | Read the `error:` line. |

## `automation/context/build_context.py`

Builds the bounded context bundle for a slice.

| Code | Meaning | What to do |
| --- | --- | --- |
| 0 | Printed or wrote the bundle. | |
| 2 | A configuration error, such as a missing queue. | Read the `stop:` line and its `hint:`. |

## `automation/context/memory.py`

Exports a granted memory bank to a snapshot.

| Code | Meaning | What to do |
| --- | --- | --- |
| 0 | Wrote the snapshot. | |
| 1 | The memory service is unavailable. | Try again when it is up. |
| 2 | Refused: the memory map is unreadable or doesn't grant the request, a credential is missing or refused, a budget is exceeded, or the snapshot directory isn't usable. | Read the `stop:` line. |

## `automation/context/swarm_wiki.py`

Runs the pinned Swarm Wiki compiler.

| Code | Meaning | What to do |
| --- | --- | --- |
| 0 | The compiler exited 0. | |
| 2 | Refused: the compiler checkout isn't a clean checkout of the pinned commit, an argument the wrapper owns was passed through, the compiler didn't finish in time, or the interpreter can't run. | Read the `stop:` line. |
| Any other | The compiler's own exit code, also recorded as `exit_code` in the evidence. | Read the compiler's output. |

## Release checks

A person runs these before creating a release tag, and `release.yml` runs them again.

### `Tools/review_evidence.py`

| Code | Meaning | What to do |
| --- | --- | --- |
| 0 | Schemas printed or supplied evidence consistent. | Verify original records and live controls independently. |
| 1 | Evidence contradicts policy. | Resolve every reported finding. |
| 2 | Usage, input or schema error. | Check both inputs against `--schema`. |

### `Tools/check_plugin_version.py`

| Code | Meaning | What to do |
| --- | --- | --- |
| 0 | Every plugin manifest and `pyproject.toml` declare the tag's version. | |
| 1 | A manifest is missing, unreadable or declares another version, or `pyproject.toml` has no `[project]` version or another one. | Fix the named file. After bumping `pyproject.toml`, run `uv lock`. |
| 64 | No tag was given. | Pass the tag. |

### `Tools/changelog_section.py`

| Code | Meaning | What to do |
| --- | --- | --- |
| 0 | Printed the tag's changelog section. | |
| 1 | The section is missing, empty, duplicated or has a malformed heading, or the changelog can't be read. | Fix `CHANGELOG.md`. |
| 64 | No tag was given, or it isn't `vMAJOR.MINOR.PATCH`. | Pass a valid tag. |

### `Tools/release_sbom.py`

Writes the release's CycloneDX SBOM from `uv.lock` with `uv export`: Boundroom's dependencies and extras, without the dev group. `release.yml` runs it.

| Code | Meaning | What to do |
| --- | --- | --- |
| 0 | Wrote the SBOM. It lists exactly the packages uv's requirements export lists, and the tag's version. | |
| 1 | uv couldn't run or failed (including a `uv.lock` that no longer matches `pyproject.toml`), its output wasn't a CycloneDX document, the tag isn't `vMAJOR.MINOR.PATCH`, the project's version isn't the tag's, the packages don't match, or the file couldn't be written. stderr says which. | Fix what stderr names: bump `pyproject.toml` and run `uv lock` for a version mismatch or a stale lock. A package mismatch means uv's preview export changed: don't publish without the SBOM. |
| 64 | The output path or the tag is missing. | Pass both. |

### `Tools/telemetry_sample.py`

Writes the sample metrics the example dashboard is checked against (`automation/examples/telemetry/`).

| Code | Meaning | What to do |
| --- | --- | --- |
| 0 | Wrote the sample, or with `--check`, the sample is current. | |
| 1 | With `--check`, the sample is stale. Or telemetry didn't start, or reported a problem while recording, and stderr says what. | Run `uv run python Tools/telemetry_sample.py`, or fix what stderr names. |

## Planning reports

These read files and print a report. They change nothing.

### `Tools/paired_effects.py`

| Code | Meaning | What to do |
| --- | --- | --- |
| 0 | The offline B minus A report was produced. | Check uncertainty and exclusions. The persistent arm remains blocked. |
| 1 | Usage or receipt error. | Check the paired protocol and input. |
| 2 | Missing or excluded cells block comparison. | Inspect the reported counts. |

### `Tools/lane_admission_report.py`

Replays a slice queue with the lane admission rule of [SPEC-014](../architecture/supervised-lanes.md) and prints how many lanes would run at once at each ceiling from 1 to 8.

| Code | Meaning | What to do |
| --- | --- | --- |
| 0 | Printed the report. | |
| 2 | The queue is missing, unreadable, not valid JSON, or fails the queue schema or integrity checks, or `--max-ceiling` is outside 1 to 8. stderr says which. | Fix the named file, or pass a ceiling from 1 to 8. |
