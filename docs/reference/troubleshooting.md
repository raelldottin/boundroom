# Troubleshooting

What to do when the supervisor or the sync tool stops. Find the message you saw, then read across. The [exit-code reference](exit-codes.md) says what each code means. Message text can change between releases, so scripts should use the codes and the JSON reports.

Before anything else, two read-only commands show the state:

```bash
python3 automation/supervisor/operator_status.py
python3 automation/supervisor/run_next.py --dry-run --include-blocked
```

The first reports the next slice, what would stop a run, the sync pin and the telemetry settings. The second lists blocked and deferred slices with their entry conditions and unblockers.

## Before a slice starts

These stop the run before it claims its next slice. That slice is unchanged, so fix the cause and run again. In a run of several slices, any slice judged earlier in the same run keeps its verdict, and its decision report is printed above the `stop:` line.

| Message | Exit | Cause | What to do |
| --- | --- | --- | --- |
| `stop: queue already has in_progress slice <id>` | 2 | Another run is working on that slice, or an earlier run was killed before it judged the slice. | See [a slice stuck in progress](#a-slice-stuck-in-progress). |
| `stop: repo is dirty outside the next slice scope:` and a list of paths | 2 | Uncommitted changes outside the next slice's `allowed_paths`. | Commit, stash or remove the listed paths. If the slice needs them, change its `allowed_paths` in a reviewed change. |
| `stop: files that a later run would read as handoffs appeared in the repository's handoff directory ...` | 2 | Such a file appeared after a runner session of this run ended, for example from a process the runner left behind, or a person or tool editing the directory. Under `run_lanes`, the same check runs before a child lane or a parent's revision or proof session builds its context, and fails that slice with `handoff_dir_tampered`. It was renamed and kept, or, if it couldn't be, it is named for you to remove. Nothing was claimed. | Read the files it names, find what wrote them, and remove any it couldn't rename. Then run again. |
| `stop: the handoff watch found earlier in this run what it couldn't rename or list ...` | 2 | Earlier in this run, the handoff watch flagged a file it couldn't rename, or couldn't list a handoff directory, for example one a runner made unreadable. The run starts nothing more, under `run_lanes` too. | Look at each path it names: remove a file it couldn't rename, restore a directory's permissions and look at what is in it. Then run again. |
| `stop: repeated failure: slice <id>'s last two attempts ...` | 2 | The slice's last two handoffs both reported `failed` with the same `validations_failed` and `files_touched`, and nothing that could change the outcome has changed since the latest attempt was claimed. No runner started. | See [a slice that fails the same way again](#a-slice-that-fails-the-same-way-again). |
| `stop: no agent command template configured.` | 2 | No `--agent-cmd` and no `policy.agent_command_template`. | Set one. The shipped command is `automation/supervisor/run_agent.sh`. |
| `stop: queue file not found: <path>` | 2 | The repository has no queue yet. | Follow the `hint:` line: copy `automation/examples/example-slices.json` and edit it. |
| `stop: not a Git repository: <path>` | 2 | The supervisor runs only in a Git working tree. | Follow the `hint:` line. |
| `cannot read HEAD in <path>` | 2 | The repository has no commits. | Commit something first. |
| `git executable not found on PATH` | 2 | Git isn't installed, or isn't on this process's `PATH`. | Install Git, or fix `PATH`. |
| `stop: the board <dir> is inside the repository` | 2 | A Kanban board must live outside the repository it schedules. | Move the board. |
| `stop: --report-file must be outside the repository` | 2 | The report would become part of the slice's changes. | Write it elsewhere. |
| `stop: runner_rules_...` | 2 | `automation/runner-rules.md` is a symbolic link, not a file, unreadable, over 32 KiB or not UTF-8. | Make it a readable regular UTF-8 file under 32 KiB. |
| `stop: prompt_fragment_unreadable` | 2 | `automation/prompts/base.md` or `slice.md` is missing, can't be read, or isn't UTF-8. | Restore the file. The sync ships both. |
| `stop: unknown_prompt_placeholder` | 2 | A customized prompt fragment uses a placeholder the supervisor doesn't fill, often one a release renamed. `--dry-run` reports it too. | See [customizing prompt fragments](../workflows/boundroom.md#customizing-prompt-fragments). |
| `stop: no eligible queued slice found.` | 0 | Nothing is `queued` with its dependencies `done`. | Run with `--dry-run --include-blocked` to see what is waiting and why. |
| `stop: run_next refused inside a supervised slice (BOUNDROOM_SUPERVISOR_SLICE_ID is set)` | 78 | It was run from inside an agent session, or the variable leaked into your shell. | Run it from a shell outside any session. In a plain shell, `unset BOUNDROOM_SUPERVISOR_SLICE_ID`. |
| `stop: another supervised run holds <path>` | 78 | A run is already going for this user on this machine. | Wait for it. The lock is released when that process exits, however it exits. |
| `stop: the unbounded profile needs BOUNDROOM_CLAUDE_ISOLATED=1 ...` | 78 | `unbounded` was asked for without declaring isolation or raising the ceiling. | Use `bounded` or `edits`, or run in a container or VM and set `BOUNDROOM_CLAUDE_ISOLATED=1`. See [runner permissions](security-model.md#runner-permissions). |
| `stop: the parent Claude Code session is in plan mode ...` | 78 | Plan mode means no edits, so no slice can run. | Leave plan mode, or run from a shell. |
| `stop: unknown Claude runner profile ...` or `... ceiling ...` | 78 | A misspelled profile or ceiling. | Use one the message lists. |
| `stop: telemetry: required, but turned off by ...` | 78 | `--telemetry-required` with telemetry off, for example by `BOUNDROOM_OFFLINE` or a repository block. | Turn telemetry on, or drop the requirement. |
| `stop: telemetry: the endpoint at <host> didn't answer` | 78 | Required OTLP telemetry can't reach its endpoint. | Check the endpoint, or drop the requirement. Without it, the run continues with telemetry off. |
| `stop: telemetry: file_dir <dir> isn't writable` | 78 | Required file telemetry can't write its directory. | Fix the directory's permissions. |
| `stop: --single-slice runs one slice and refuses --autonomous-limit.` | 64 | The two flags contradict each other. | Pass one. |

A run that stops with exit 78 naming a `REPO_AUTOMATION_*` or `OWLORY_*` variable found one of the old names, which were removed in v0.7.0. Set the `BOUNDROOM_*` name the message gives, or unset the old one; the [upgrade guide](../workflows/upgrading.md) lists every replacement. Beside its new name, an old one only warns, because it was already ignored.

## A bounded runner cannot perform a validation

Run `run_next.py --dry-run` and inspect `validation_warning`. A leading `proof:` marker
ignores case and leading whitespace. It grants no Bash permission. The original requirement
still counts when judging the handoff. Other prose cannot reliably be distinguished from a
command name. Review every entry before admitting the slice.

For example, replace `proof: inspect the rendered screen` in a reviewed queue change.
List the actual test command under `required_validations`, describe the inspection in the
acceptance criteria and name the required evidence under `manual_proof`. Supply the proof
file under the configured proof root with the slice and observed commit. Check that the
command can run within the selected filesystem and network permissions.

## Large handoff directories

A directory deny would also block the current handoff. Boundroom therefore keeps an
individual edit denial for each previous file in an owned handoff directory. This costs
one directory walk and linear settings space. The large-history runner profile test uses
803 previous files named `S-0000.json` through `S-0802.json`. Their 803 rules alone
occupy 32,923 bytes as a JSON array with Python's default `json.dumps` separators, before
settings indentation. This measures size only. Keep the denials intact when tuning a consumer.

## During a slice

These happen after the slice is claimed. The supervisor marks the slice `failed`, prints a failure report, and exits as shown. To try again, fix the cause, then set the slice back to `queued` in a reviewed change to the queue.

| Failure reason, or what you see | Exit | Cause | What to do |
| --- | --- | --- | --- |
| `agent_exit_nonzero`, with `Agent command exited with code 69` | 69 | The runner isn't installed, or a Hermes file is missing. | Install it, or set `BOUNDROOM_CLAUDE_BIN`, `BOUNDROOM_CODEX_BIN` or `BOUNDROOM_HERMES_BIN`. |
| `agent_exit_nonzero`, with `Refusing BOUNDROOM_AGENT_RUNNER=<x> inside <harness>` | 78 | The requested runner isn't the harness the run started from. | Unset `BOUNDROOM_AGENT_RUNNER`, or run outside any harness. See [runner selection](../workflows/boundroom.md#runner-selection-outcomes). |
| `agent_exit_nonzero`, with `No enclosing agent harness` | 78 | A headless run left the runner as `auto`. | Set `BOUNDROOM_AGENT_RUNNER` to `claude`, `codex` or `hermes`. |
| `agent_exit_nonzero`, with `BOUNDROOM_CLAUDE_RUNNER_MAX_TURNS must be a positive integer` | 64 | The turn cap isn't a positive integer in plain digits, or is above 100000. Claude Code didn't start. | Set it to a number such as `40`, or unset it for no cap. |
| `agent_exit_nonzero`, with `Claude Code stopped with error_max_turns` | the runner's | The session reached `BOUNDROOM_CLAUDE_RUNNER_MAX_TURNS` before it finished. `slice_run.runner.turns` says how many it took. | Split the slice, or raise or unset the cap. |
| `agent_exit_nonzero`, any other code | the runner's | The runner itself failed. | Read the runner's output above the failure report. |
| `agent_timeout` | 124 | The agent command timed itself out. | Split the slice, or give the command more time. |
| `runner_waited_for_quiet_machine` | 2 | With `--quiet-wait-limit`, the session only waited for the machine to quiet down (a `sleep` or load-average poll with almost no CPU) for that many seconds. The supervisor stopped it, moved any handoff it wrote aside to `<name>.stopped`, started it once more with a note not to wait, and the second session waited too. The report's `slice_run.runner.stopped_sessions` shows each stopped session. Each session had its own budget and turn caps. | Run the slice when the machine is less loaded, give its validations a lower parallelism, or split it. If the runner was polling work the supervisor can't see, such as a Docker container or a remote CI job, run the slice without the flag. Without the flag nothing is stopped early. |
| `supervisor_error`, with a timeout | 2 | The session ran past `policy.handoff_timeout_seconds`. | Split the slice, or raise the timeout in a reviewed change. |
| `handoff_missing` | 2 | The session ended without writing its handoff, for example because it reached its budget or turn limit. | Read the runner's output. Check that the prompt names the handoff path. |
| `handoff_invalid` | 2 | The handoff can't be read, for example because a directory is at its path, isn't valid JSON, or doesn't match the schema. | Check it against `automation/schemas/handoff.schema.json`. Later runs skip it when they look for the previous handoff. |
| `handoff_slice_mismatch` | 2 | The handoff names another slice. | Check the runner's prompt and the handoff. |
| `handoff_dir_tampered` | 2 | A file a later run would read as a handoff appeared or changed in a handoff directory while the session ran, beside its own handoff: a `.json` named as an attempt, a symbolic link, or one holding a `slice_id`. Only the supervisor writes there. In the repository's handoff directory, every session running then fails, because which runner wrote it can't be told. In a session's own directory (a lane's worktree or a child's), that session fails, whoever wrote it. A child lane, or a parent's revision or manual-proof session, that never started because such a file was found before it fails with this reason too, and the file may be a person's or a tool's. So does a session whose handoff directory couldn't be listed when it ended. | Read the files the reason lists: each was renamed to `<name>.rejected-<handoff>`, kept, and no run reads it as a handoff. A file the reason says couldn't be renamed must be removed by a person before the next run. Find out what wrote it before you queue the slice again. The `.rejected-*` files stay until you remove them. |
| `git_error`, with `HEAD no longer descends from the commit the slice started at` | 2 | The session reset, rebased or switched branches, which hides what it changed. | Inspect the branch. Runners must add commits, not rewrite them. |
| `git_error`, with `Git error after slice <id> ran` | 2 | Git failed while the supervisor measured the slice after the session: listing dirty paths, listing its commits or reading HEAD. | Run `git status` in the repository and fix what it reports, such as a lock file left by a killed Git process. |
| `supervisor_error`, with `Supervisor error while handling slice` | 2 | The supervisor met an error after the session and before the verdict was recorded: while it replayed validations, judged the handoff, or wrote the verdict to the queue or board. | Read the error in the reason. A board or disk error is usually transient: fix it, then set the slice back to `queued`. If it is a supervisor bug, report it with the failure report. |

## After a slice is judged

The run exits 0. The decision report's `decision` and `reason` say what happened.

| Decision | What to do |
| --- | --- |
| `stop_failed`, with missing or failed validations | Read `required_validation_failures` and the replays. Run the command yourself, fix the cause, and requeue the slice in a reviewed change. |
| `stop_failed`, with paths outside scope | Read `dirty_paths_outside_scope` and `files_touched_outside_scope`. Either the slice's `allowed_paths` were too narrow, or the session strayed. Revert the stray change, or widen the scope in a reviewed change. |
| `stop_failed`, with too many files changed | The slice is bigger than `max_files_changed`. Split it. |
| `stop_failed`, with missing manual proofs | Read `missing_manual_proofs`. A proof must exist under the proof root and name the slice and the commit the supervisor observed. |
| `stop_blocked` | The session reported it couldn't proceed. Read its handoff, then do the unblocker it names, or queue one. |
| `stop_for_review` | Review the slice, as the reason says: the autonomous limit was reached, or the handoff recommended something other than the next eligible slice. Then run again. |

`handoff_summary.py --handoff <file> --report <report>` prints a short summary that keeps the session's claims apart from the supervisor's evidence.

### With `--quiet-wait-limit`

With the flag, the runner runs in a session of its own, without a controlling terminal:

- **Ctrl-Z suspends only the supervisor.** The runner keeps working, unwatched and without its timeout, until you resume the supervisor with `fg`. To stop a run, press Ctrl-C: the supervisor stops the runner first, and a second Ctrl-C waits for that stop to finish rather than cutting it short.
- **What a session leaves running after it exits** isn't reached by a later Ctrl-C or a closing terminal, as it would be without the flag.
- **A session that works hard can look busier than it was:** a finished child's CPU may be counted twice. That can delay a stop for waiting, never cause one.

## A slice that fails the same way again

Before it claims a slice, `run_next.py` reads the slice's last two handoffs. `run_lanes.py` does the same for each slice it admits. When both reported `failed` with the same `validations_failed` and the same `files_touched`, and nothing has changed since the latest attempt was claimed, it stops with `stop: repeated failure`, exit 2, and starts no runner. A third run would most likely fail the same way and spend another session. The slice stays `queued`. A dry run stops the same way.

Any of these counts as a change, and the slice runs:

- **its contract:** any field of its queue entry apart from `status` (for example `allowed_paths`, `required_validations`, `notes` or `max_files_changed`), or the queue's `policy`, compared with the queue file in the commit the latest attempt ran against. An edit counts whether or not it is committed;
- **a commit:** any commit since that attempt was claimed that changes a path other than the queue file and the handoff directory. That includes a supervisor-owned file, such as a `Makefile` a validation runs;
- **an uncommitted change** to a path other than those two.

The check doesn't see the agent command, the runner profile or model, the environment, files Git ignores, installed tools, or a cause that has passed, such as a network outage. When the fix is one of those, pass `--allow-repeat-failure` to run the slice anyway.

Under `run_lanes`, the refusal stops admission for the rest of the run, as any refusal before a claim does. Lanes already running finish, and the run exits 2. The `boundroom.lanes.admission` metric still counts the refused slice as `admitted`, as it counts the slices of the other refusals.

What the check reads, and what it can't see:

- An attempt is a handoff the supervisor named when it claimed the slice, `<claim time>-<slice>.json`, in the handoff directory. An attempt that left no handoff, such as a runner that crashed or timed out, isn't counted. Only a regular file is an attempt.
- **Forged attempts.** Nothing stops a runner, a process it left behind or a person from writing in the handoff directory, which Git often ignores. Two well-named `failed` handoffs for a slice, claimed in the past, count as its attempts and can make the supervisor refuse it. A refusal like that is never permanent: any commit outside the queue file and the handoff directory, an edit to the slice's contract, or `--allow-repeat-failure` clears it. A forged claim time later than now is ignored. Within a run, the handoff watch fails a runner session that writes such a file and renames it (`handoff_dir_tampered`); between runs, such as from a process a runner left behind or from a person, nothing watches the directory.
- A claim time later than now, or one that isn't a real time, such as month 13, is unknown, and the slice runs. The supervisor names a handoff by its clock when it claims the slice, so such a name came from somewhere else, or the clock went back.
- Only a handoff that reported `failed` counts. A `done` handoff the supervisor rejected (a failed replay, a path outside scope or a missing proof) doesn't, because the handoff doesn't record why it was rejected. Neither does `blocked`.
- The commit an attempt ran against is where `HEAD` was at its claim time, read from Git's reflog for `HEAD`. If the reflog doesn't reach back that far, for example in a fresh clone, the slice runs. A reflog entry is dated with the committer date, so a fix committed with `GIT_COMMITTER_DATE` set to before the claim can look like the commit the attempt ran against, and the slice is still refused. Commit it without that setting, or pass `--allow-repeat-failure`.
- When anything can't be read, the slice runs as it would without the check. That includes a queue file outside the repository or not committed, and a Kanban board, which is never checked.

## A slice stuck in progress

A slice stays `in_progress` when a run stops before it judges the slice: the process is killed or its machine stops, or the queue or board refuses every write after the claim. In that last case the failure report's `queue_status` is `in_progress`, and its `reason` says recording the failure also failed. Any other error from the claim until the verdict is recorded marks the slice `failed` and prints a failure report. The supervisor has no reset command, on purpose: deciding what happened to half-finished work is a person's call.

1. Make sure no run is going: look for a `run_next.py` process, for example with `pgrep -fl run_next.py`. A dry run doesn't take the run lock, so it can't tell you.
2. Look at what the slice left: its commits since it started, any handoff in `automation/handoffs/`, and the working tree.
3. Decide. To retry, revert or keep its partial work, then set the slice back to `queued`. To give up, set it to `failed` with a note. Make the change in a commit a person reviews.

On a local Kanban board, a claim has a time limit. Any write to the board releases expired claims, and `local_board.py expire` releases them without changing anything else.

## Sync

The sync tool exits 2 and prints `boundroom-sync: error:` with the reason. It changed nothing.

| Message starts with | Cause | What to do |
| --- | --- | --- |
| `refusing to import over locally modified files` | A file the sync would replace has uncommitted changes in the consumer. | Commit, stash or revert them. |
| `refusing to import into ...` | The target is the canonical repository, inside it, contains it, or is another checkout of it. | Point `--target` at the consumer. |
| `refusing to import without --pin` | `--sync` needs the full commit to import. | Pass `--pin <full-sha>`, from a release tag. |
| `source repository identity mismatch` or `... cannot be established` | The source's `origin` isn't `--expect-remote`, or it has none. | Sync from a clone of the canonical repository. |
| `canonical source has uncommitted changes` or `source is not at the pinned commit` | The source checkout isn't clean at the pin. | Check out the pinned commit in a clean clone. |
| `canonical source failed its own quality gate` | The source doesn't pass `make reusable-check`. | Sync from a released tag, which passed it. |
| `missing_runtime_dependency: ...` | The consumer's Python lacks a package the synced code needs. | Install it, or pass `--runtime-python` to name the right interpreter. |
| `forbidden import destination ...` or `forbidden source ...` | The manifest names a place the sync may never write, or a file it never ships. | Use the release's own manifest. |
| `manifest ...` | The manifest is missing or invalid. | Use the release's own manifest. |

`--check` exits 1 with `result: drift found` when the consumer's copy doesn't match its pin. Run the sync from the pinned release and deliver it as a pull request. A consumer whose pre-push hook runs the same check, as Owlory's does, can't push until the drift is fixed. `--status` exits 1 with `result: attention needed` and says what needs it.

## Reporting a problem

Include the exit code, the `stop:` or `error:` line, the decision or failure report, and the output of `operator_status.py --json`, which never shows a telemetry endpoint or header. Leave out handoffs and prompts that hold your repository's content unless you mean to share it. Report a suspected vulnerability privately, as [`SECURITY.md`](https://github.com/raelldottin/boundroom/blob/main/SECURITY.md) describes. Other issues go to [the issue tracker](https://github.com/raelldottin/boundroom/issues).
