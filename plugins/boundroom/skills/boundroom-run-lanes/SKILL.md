---
name: boundroom-run-lanes
description: Run this repository's Boundroom lane controller, run_lanes, once, then stop and report each lane's decision, the held slices, how each finished lane was integrated, the exit code and anything left for --reconcile. Use when asked to run queued slices in lanes, run several slices at once, or drive the queue from a dynamic workflow in a repository that has adopted Boundroom.
license: GPL-2.0-only
---

# Run slices in lanes

This skill drives the lane controller that `Tools/boundroom-sync.sh` copied into the repository you are working in. That copy, its queue and its gates decide which slices run, how many lanes run at once, and what lands. This skill only starts it, once, and reports what it did.

## Before you run anything

Run each check as its own command. Don't join them with `&&`, `;` or a pipe: a harness with a narrow command allowlist can refuse the combined form.

1. Work from the repository root. Run `test -f automation/supervisor/run_lanes.py`. If it fails, run `test -f automation/supervisor/run_next.py`. If that fails too, stop and say: "This repository has not adopted Boundroom." If only `run_lanes.py` is missing, stop and say the synced copy predates lanes and needs a sync to a newer Boundroom release. Either way, run nothing else: don't use a copy of `run_lanes.py` from anywhere else, such as this plugin, another checkout or the Boundroom repository.
2. Run `python3 automation/supervisor/run_lanes.py --help` and read its output for `--max-lanes` and `--reconcile`. If the command fails, report its error and stop; don't install anything or switch to another copy to get past it. If either flag isn't listed, stop and say the synced copy is too old for this skill and needs a sync to a newer Boundroom release.
3. Read the queue file, `automation/queue/slices.json` or the `--queue` path the user gave, without changing it. Note its `policy.max_lanes` (1 when absent) and `policy.consecutive_autonomous_limit`.

## How many slices and lanes

One run starts slices until nothing is left to start, at most `max_lanes` at a time and at most `consecutive_autonomous_limit` in total, child lanes included. So one run can start several slices, one after another, even with one lane. Tell the user both numbers before the run.

- If the user didn't give a number, don't pass `--max-lanes`. The run uses the queue's own ceiling.
- If the user gave a number of lanes at once, pass `--max-lanes` with exactly that number. It can only lower the ceiling: `run_lanes` refuses a number above the queue's with exit 78, and one below 1 with exit 64. Report the refusal and stop. Don't pick another number yourself; ask the user.
- If the user asked for a number of slices in total: for one, pass `--single-slice`; for the queue's `consecutive_autonomous_limit` or more, run as usual and tell them the run stops at that limit. For any other number, stop and ask, because this skill never passes `--autonomous-limit`.
- Never edit the queue. `max_lanes` is meant to change only in a reviewed change to the queue, and `run_lanes` enforces whatever the queue file says when it runs. Raising `max_lanes` or `consecutive_autonomous_limit`, adding `integration_validations`, or giving a slice `delegation` is a person's decision, because more lanes and child lanes mean more agent sessions: it is spend, made in a reviewed change to the queue, not by this skill.

## Preview

Run the preview first, with the same flags you will use for the run, except `--report-file`: a preview given a report file writes its own package there, and the run's report would then begin with it.

```bash
python3 automation/supervisor/run_lanes.py --dry-run
```

It launches no agent and changes nothing. It prints `lanes:` lines on stderr: the ceiling, the slices it would start first, each slice it holds and why (an overlap with another slice's paths, an exclusive slice, the ceiling or the run's budget), and the worst-case session time of those first slices. That time doesn't count slices started later in the run. Then it prints the first slice's JSON package on stdout. Keep the `lanes:` lines for the report.

If the preview exits with a code other than 0, it refused before anything started. Report the exit code and the `stop:` line, see [Refusals](#refusals), and stop. If it would start nothing, it says so, usually with `stop: no eligible queued slice found.`; report that and stop without the run.

A clean preview doesn't promise the run will start: it doesn't take the run lock, and the checks for a kept or dirty worktree happen just before a slice is claimed.

## The run

```bash
python3 automation/supervisor/run_lanes.py
```

Always add `--report-file <file>`, naming a new file outside the repository, such as one in your scratch or temporary directory: it gets each decision report as one JSON line, apart from the runners' own output. Pick a file that doesn't exist yet, because `run_lanes` appends to it.

You may append these flags when the user asks for them: `--max-lanes <n>` and `--single-slice` as above, `--include-blocked`, `--queue <path>`, `--handoff-dir <path>`, and `--memory-config <file> --memory-project <name>`.

Your plugin options, set in Claude Code's `/config`, come next. For each line below whose value isn't empty, add its flag with exactly that value. Leave out any line whose value is empty: the supervisor's own default then applies, and telemetry stays off.

- `--runner-profile` `${user_config.claude_profile}`
- `--runner-profile-ceiling` `${user_config.claude_profile_ceiling}`
- `--telemetry` `${user_config.telemetry}`
- `--telemetry-capture` `${user_config.telemetry_capture}`
- `--telemetry-runner` `${user_config.telemetry_runner}`

These are the user's own standing choices, so passing them is the user asking. Don't add any other telemetry or profile flag unless the user asks for it in this request, with exactly the values they gave, and never put a header or token on the command line. If the supervisor refuses a value, report the refusal and don't change the value.

Never add `--autonomous-limit`, in any form: it can raise the run's budget above the queue's `consecutive_autonomous_limit`. Never add `--board` or `--kanban-board`: `run_lanes` works with the JSON queue only and refuses them. Never set or change `XDG_STATE_HOME`, `HOME` or any `BOUNDROOM_` variable, and never add `--queue` or `--handoff-dir` the user didn't ask for, to get past a refusal.

The run stays in the foreground until no lane is running and nothing is left to start, which can take longer than any one command timeout. Run it so that a timeout can't kill it: in Claude Code, start it as a background command, and don't report or end your turn until the notice that it ended has arrived. In another harness, run it in the foreground only if that harness puts no timeout on a command. A harness that stops the run stops every running lane, and their slices are recorded `failed`; a run killed outright leaves them `in_progress` for `--reconcile`. While it runs, don't stop it, don't start anything else that writes the queue, and don't run it a second time.

## After it returns

Report:

- the exit code. With several lanes it is the code of the first lane that stopped the run with a code other than 0, in the order the lanes ended, or 0;
- the preview's `lanes:` lines: the ceiling, the slices it would start first and the held slices with their reasons;
- one line per decision report in the report file, in the order the lanes ended: `slice_id`, `decision`, `queue_status`, `reason`, and from its `lane` block, `merge_commit`, `worktree_kept` and the `worktree` when it is kept. A report without a `lane` block is about a slice that was refused before it was claimed;
- how each finished lane was integrated. Reports have no reason-code field, so tell the cases apart by `queue_status`, `merge_commit` and the `reason` text:
  - `done` with `merge_commit` `null`: fast-forwarded onto the branch;
  - `done` with a `merge_commit`: merged with that merge commit, after the queue's integration validations passed at it;
  - `failed`, and the `reason` says merging "conflicts in": a merge conflict, with the conflicting paths. Nothing was merged;
  - `failed`, and the `reason` says "Integration validation" at a merge commit: it failed there, and the merge was undone. At "the final head" instead: a delegating slice's validations failed before a fast-forward, and the branch didn't move;
  - `failed`, and the `reason` starts "Supervisor error integrating slice": the slice passed its gates, but landing it failed, for example because something else moved the branch;
  - `failed`, and the `reason` names uncommitted changes: the slice left work uncommitted in its worktree, so nothing landed;
  - anything else that isn't `done`: the slice's own verdict. It wasn't integrated;
- every `stop:` or `warning:` line it printed, word for word. `stop: no eligible queued slice found.` at the end of a run only means the queue has nothing more to start;
- the handoffs `run_lanes` copied into the handoff directory (`--handoff-dir`, `automation/handoffs/` by default) for the slices that landed;
- anything left for `--reconcile`: a `stop:` line that says to run it, or an exit of 130, 143 or 129 that left a slice `in_progress`.

A worktree that is kept holds a slice's work. Name its path. Don't remove it or its branch: a person recovers the work first, and `run_lanes` refuses to start the next lane while it is there.

Then stop. Do not run `run_lanes` again, run `run_next`, start a slice or a runner yourself, schedule a later run, or loop. Don't push the branch, merge it or open a pull request: the lanes landed on the repository's own branch, and that branch reaches `main` the way the repository's changes always do. If the user wants another run, they invoke this skill again.

## Refusals

When `run_lanes` refuses, report its exit code and its `stop:` line, and don't work around it. Don't commit, stash, reset, clean, check out, remove a worktree or delete a branch to get past a refusal, even when the `stop:` line suggests it: tell the user what it names, and leave the action to them.

- **Exit 78, no integration validations.** The queue's `max_lanes` is above 1, or a slice not yet `done` has `delegation`, and `policy.integration_validations` is empty. Naming those validations is a reviewed change to the queue. Say so; don't edit the queue and don't retry with `--max-lanes 1`, which is refused the same way.
- **Exit 78 or 64, `--max-lanes`.** See [How many slices and lanes](#how-many-slices-and-lanes).
- **Exit 78, another supervised run, or a run inside a supervised slice.** Another run holds the run lock, or this session is itself a slice's runner. Report it and stop.
- **Exit 2, a board.** `--board` or `--kanban-board` is refused until board claims can be renewed per lane.
- **Exit 2, an unreconciled attempt.** A slice is still `in_progress`, or a lane attempt record is open or unreadable, from a run that was interrupted. Run `python3 automation/supervisor/run_lanes.py --reconcile --dry-run`, which changes nothing, and report each slice in its `reconcile.slices`: the `queue_status` it would record, its `reason_code` and `reason`, and its `worktrees`. Then tell the user what reconcile changes before you ask:
  - a slice becomes `done` only when the supervisor's own `done` verdict on a judged head is already on the branch. Reconcile then **removes** that slice's worktree and branch and its child lanes' worktrees;
  - every other slice becomes `failed` with `supervisor_error`, and its lane worktree is kept;
  - for every slice it resolves, either way, it **removes** any scratch merge worktree an interrupted merge left beside the lane's (`<worktree>.merge`).

  Run `python3 automation/supervisor/run_lanes.py --reconcile` only after the user says yes. Report what it recorded, then stop. Don't start the run in the same invocation; the user invokes this skill again.
- **Exit 2, a kept worktree, a dirty worktree or a detached `HEAD`.** Report the path or the state the `stop:` line names, and stop.

## Schedules

Running this skill, or `run_lanes`, on a schedule, in a loop or from CI is a schedule, and a schedule needs a person's approval. Don't set one up from this skill.

## What this skill does not guarantee

These instructions guide you; they don't enforce anything. The enforcement is `run_lanes` itself and the supervisor's gates: the ceiling it refuses to raise, the run lock, the admission rule, every lane's scope, file budget, handoff and validation checks, and the integration validations at each merge commit. They enforce what the queue file says when the run starts; whether that file holds only reviewed changes is up to the repository's own review. A plain `run_lanes.py` can start as many slices as the queue's `consecutive_autonomous_limit` allows, and a caller can raise that limit with `--autonomous-limit`. Don't run it that way from this skill.
