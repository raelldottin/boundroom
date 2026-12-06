# SPEC-017: a supervised super team for one slice

Status: **proposed, not implemented** (2026-12-06), in the pull request that adds it. Nothing in this spec exists yet. Merging that pull request, with a person's approving review, accepts the plan and the decisions listed under "Decisions this spec asks for". Each delivery slice below is still its own pull request with its own approval. A slice marked *owner gate* needs a person's decision before the agent starts it.

Related: [SPEC-014](supervised-lanes.md) (lanes, lane plans, child lanes, `run_lanes`), [SPEC-008](agent-agnostic-board.md) (runner profiles), [SPEC-012](effectiveness-proof.md) (how a treatment is measured), [SPEC-016](batch-execution.md) (runner-native batch work as lane plans).

## The request

The owner asked (2026-12-06) how Boundroom could run a slice as a "super team":

1. **Super team lead**, passing handoffs on verbatim;
2. **Design:** a council of models proposes, votes blind, and merges;
3. **Build and check:** lanes on disjoint files, each checked by a fresh verifier;
4. **Specialist review:** a team of three or four reviewers in distinct roles;
5. **Ship** when all approve. Blocking findings go back to the build step and are reviewed again by fresh reviewers.

SPEC-014 already covers most of step 3: a slice with `delegation` may get a lane plan, its children run as supervised lanes, and the supervisor judges each child and then the parent. This spec adds what is missing: the council that writes the lane plan, the verifier, the reviewers, and the fix loop between them. It keeps the lead what it is today: the supervisor, which is code.

## Terms

- **Team slice.** A slice whose queue entry has the new `team` field.
- **Phase.** One step of a team slice: propose, vote, merge, build, verify, review or fix. Every phase runs as runner sessions the supervisor starts, judges and records.
- **Team session.** One runner process in one phase, with one role. Like a lane's runner, it starts fresh: it remembers nothing from any other session.
- **Judge session.** A team session that may not change the repository: a proposer, voter, merger, verifier or reviewer. Build and fix lanes are not judge sessions.
- **Proposal.** A lane plan with its rationale, written by one proposer.
- **Finding.** One problem a verifier or reviewer reports, in the findings schema below. A finding is *blocking* or *non-blocking*.
- **Round.** One review of the whole slice, and the fixes that follow it. `max_rounds` counts reviews. A verifier's block is fixed inside the round it happens in, and counts against `max_fix_lanes`, not against rounds.

## What stays true

The rules of SPEC-014's "What stays true" all hold. Team slices add these:

1. **The lead is the supervisor.** No model chooses the next phase, counts votes, maps findings to lanes or decides that a slice ships. Each of those decisions is a pure function with output-based tests.
2. **Team phases only add gates.** Every lane still gets every gate (SPEC-014 invariant 3). A reviewer's approval never passes a slice that a gate fails, and a passing gate never overrides a blocking finding. A team slice can only be stricter than the same slice without `team`.
3. **Review is not optional for the runner.** Every team slice that reaches a `done` verdict is reviewed, whether or not its runner delegated. No model can skip a phase by choosing how to do the work.
4. **Handoffs pass verbatim.** A phase receives the earlier phases' artifacts as they were written, byte for byte, quoted as data under the slice's reviewed title and objective, and the decision report records each one's `sha256`. The supervisor never summarizes them, and no model summarizes for another, except the merger, whose output is a checked lane plan. A model's text grants nothing, as SPEC-014 already says of a child's `objective`.
5. **No new store.** Proposals, votes, verdicts and findings are attempt evidence, kept in the parent's handoff directory beside its handoff, as SPEC-014 keeps child handoffs. They aren't queue entries, and no gate outside this slice reads them.
6. **Judges write nothing and run nothing.** The supervisor enforces that for every judge session, whatever profile the run chose (see "The judge profile"). A judge runs no command, so no code from the commit it judges runs beside it. Only build and fix lanes write code, and they are ordinary child lanes.
7. **Ship is not merge.** A team slice that ships is marked `done` and integrated onto the repository's branch as SPEC-014 integrates any slice. That branch reaches `main` the way the repository's changes do today. In Boundroom, that is a pull request with the required checks and a person's approval.
8. **Off unless the queue says so.** Only `run_lanes` runs a team slice. `run_next` refuses one, before claiming it, as it already refuses a slice with `delegation`, so a team slice can't run unreviewed through `run_next`, a board or the `boundroom-run-next` skill. Nothing else changes in `run_next`, and `run_lanes` is unchanged for every slice without `team`.

## Why in the supervisor

A runner can already run this pattern inside one lane, with Claude Code's own sub-agents or a Workflow script. That is agent-native delegation (SPEC-014): the supervisor sees none of it, the reviewers answer to the same session that wrote the code, and nothing records who proposed, who voted or what was found. With the supervisor as lead, every judge runs under a profile the supervisor wrote, every finding is evidence, and a reviewer's verdict comes from a session the author didn't start and can't steer while it runs.

That isn't independence. The author's diff and handoff reach every judge verbatim, so the author can write text aimed at its reviewers, and judges of one model family share blind spots. The spec doesn't claim judges are independent. RA-TEAM-009 measures how often they are fooled.

## Opting in

A slice opts in with a new optional field. Adding it is a spend change, reviewed like `delegation` and `max_lanes` (*owner gate*):

```json
"team": {
  "council": {
    "proposers": [
      {"role": "minimal-change", "model": "opus"},
      {"role": "test-first", "model": "sonnet"},
      {"role": "risk-averse", "model": "sonnet"}
    ],
    "voters": {"count": 3, "model": "opus"},
    "merge": {"model": "opus"}
  },
  "verifier": {"model": "sonnet"},
  "reviewers": [
    {"role": "correctness", "model": "opus"},
    {"role": "security", "model": "opus"},
    {"role": "tests", "model": "sonnet"},
    {"role": "operability", "model": "sonnet"}
  ],
  "max_rounds": 2,
  "max_fix_lanes": 4,
  "session_budget_usd": 5,
  "budget_usd": 60
}
```

- **Roles** name entries in a role catalogue that Boundroom ships, `automation/team/roles/<phase>/<role>.md`, one prompt per role. The queue picks roles. It doesn't write prompts, so every prompt is versioned, reviewed and tested here, and a consumer gets new roles only through a sync.
- **Models** are passed to a Claude Code runner as the new `BOUNDROOM_CLAUDE_RUNNER_MODEL`, which `run_agent.sh` turns into `--model`. Today a model can be set only for a whole run: an `ANTHROPIC_MODEL` the caller sets reaches every Claude Code runner, and the Hermes runner takes `HERMES_INFERENCE_MODEL`. Nothing chooses a model per session. The schema accepts Claude Code's aliases and full model ids, and an absent `model` leaves Claude Code's default.
- **What needs what.** `reviewers` is required, because the review step is where most of this spec's value lies. `council` requires `delegation`, because its output is a lane plan. `verifier` works with or without a plan: it checks each child, or the slice's single lane when there is no plan.
- **Limits.** The schema caps proposers at 4, voters at 5, reviewers at 4, `max_rounds` at 3 and `max_fix_lanes` at 8.
- **Session cap.** `session_budget_usd` is each team session's `--max-budget-usd`, in place of the fixed $5 a profile sets today, and each role may set its own. The schema caps it at $20.
- **Budget.** `budget_usd` caps the whole team slice: every session in every phase, child and fix lanes included. The schema caps it at $200. It is a **soft** cap, because Claude Code checks `--max-budget-usd` between turns, so a session can end a little past its own cap. The supervisor keeps the overshoot small:
  - Before starting a session, it **reserves** that session's cap plus a 25% margin, and refuses to start it if the reservations and the costs already settled would pass `budget_usd`.
  - When the session ends, its reservation is replaced by the `cost_usd` it reported (the `slice_run.runner` block of #368), or kept in full if it reported none.
  - Once settled costs reach `budget_usd`, no session starts.

  So parallel sessions can pass the budget only by their own overshoot beyond the margin. Running out of budget fails the slice with `team_budget_exhausted`, and its work is kept at a checkpoint ref as SPEC-014's recovery keeps it. The report gives the final total, including any overshoot.

### Which runners

A team slice runs only with the Claude Code runner and supervisor-written runner settings. `run_lanes` refuses a team slice, with exit 78 before claiming anything, when:

- the runner is Codex or Hermes, whose branches of `run_agent.sh` ignore runner profiles;
- the run chose the `custom` profile, whose settings file is the operator's own;
- the run set only `BOUNDROOM_CLAUDE_PERMISSION_MODE`, so no profile applies.

Only Claude Code is approved on the owner's machine, so a council there mixes Claude models and roles, not vendors. Models of one family share blind spots, so this spec doesn't claim that their votes or reviews are independent; the evaluation and benchmark below measure what they add. A per-role `runner` (Codex, Hermes) would first need a judge profile those runners honor, and is a later owner decision.

## The judge profile

SPEC-008's profiles all allow edits. RA-TEAM-002 adds `judge`, which the supervisor applies to every judge session itself, whatever profile the run chose for its build lanes:

- **Tools.** Read, Grep and Glob, and nothing else: no Bash, no web tools, no MCP servers. The settings deny `Edit` (the rule Claude Code applies to all its file-writing tools) for every path, and deny `Read` under `.git`, so a judge can't read other lanes' refs or the checkpoint refs.
- **No commands.** A judge runs no git command and no validation. Everything it would have run, the supervisor runs first and hands it as input: the lane's diff and commit messages from its base to its head, rendered by the supervisor, and the supervisor's own validation replay with its output. Code from the commit being judged never runs alongside a judge, so it can't touch the judge's verdict.
- **Output.** The judge's artifact is its final message. The supervisor sets `BOUNDROOM_CLAUDE_RUNNER_RESULT_FILE` (#368), `run_agent.sh` redirects Claude Code's JSON result there, outside the session's reach, and the supervisor reads the result's text as the artifact.
- **Ceiling.** `judge` sits below `bounded`, so every ceiling admits it.
- **Workspace.** Each judge session runs in a fresh worktree at the commit it judges, removed when the session ends. It never sees another session's worktree.

RA-TEAM-002's tests show that a judge session can't change its worktree or write any file, can't read under `.git`, and has no tool beyond the three.

## Team prompts and artifacts

A judge session doesn't get the prompt `run_next` renders, which tells a runner to commit, lists what it may run and asks for a handoff. Each phase has its own prompt template in the role catalogue, rendered with the slice's title, objective, `acceptance_criteria`, `edge_cases` and `non_goals` (#367), the phase's inputs quoted as data, and the artifact's schema.

Each artifact is checked against its schema. A missing or invalid artifact, from a session that crashed, timed out, stopped at its budget cap or ended without a final message, gets **one retry** in a fresh session, which counts against the budget like any other. A second failure fails that session with the new reason `team_artifact_invalid`, with the consequence each phase gives below.

## Phase 1: design (the council)

1. **Propose.** Each proposer gets the slice and its role prompt, and returns a proposal: a lane plan in `lane-plan.schema.json` and a rationale of at most 4,000 characters. The supervisor runs SPEC-014's plan checks on each plan, plus the team checks (see "Team plans"). A proposal that fails a check, or whose proposer failed, is dropped from the vote, and the decision report says why.
2. **Vote anonymized.** The supervisor puts each valid plan in a canonical form: keys sorted, children ordered by their dependencies and then by their paths, and child ids replaced by C1 to Cn. It shuffles the plans, with a seed it records, and labels them P1 to Pn. Voters see only those canonical plans, never the rationales. That hides who wrote each plan from the structure, but not from the children's `objective` text, which a voter needs to judge the plan and which may still read like its author. So the vote is anonymized, not blind, and the spec claims no more. Each voter, in a fresh session, receives every labelled plan and the slice, and returns a full ranking with one reason per plan. The pure function `team_vote.tally(rankings)` counts the votes with a Borda count. A tie goes to the plan whose children's `max_files_changed` add up to less, then to the lower label.
   - A voter that fails after its retry is left out of the tally, and the report says so. With no valid ranking, the winner is the plan the tie rule would pick.
   - A voter running the same model as a proposer may still prefer that model's plans. The report records each voter's model and each proposer's, so that bias can be measured.
   - With one valid proposal, the vote is skipped. With none, the slice fails with `lane_plan_invalid`, as a bad plan fails it today.
3. **Merge.** One session receives the winning proposal and the others, with their rationales, ranked, and may fold the others' points into the winner. It returns one lane plan. That plan is checked like a proposal. If it fails a check, or the merger fails, the supervisor uses the winning proposal unchanged, and the report records the fallback. `"merge": null` skips this step.

The checked plan takes the place of the lane plan a parent runner writes in SPEC-014, under the same limits: `max_children` and the parent's file budget.

## Team plans

Every lane plan of a team slice, whether a council or the parent's runner wrote it, gets one more check: no two children's `allowed_paths` may overlap, by the rule `lane_admission` uses. Each changed file then has one author lane, which the fix loop depends on.

SPEC-014 lets a parent's runner revise its plan once, between children. A team slice can't: the fix loop takes that role, and a `revise_after` in a team slice's plan fails the plan with `lane_plan_invalid`.

## Phase 2: build and check (lanes and verifier)

1. **Build.** Without a plan, the slice's own runner does the work in its lane, as today. With a plan, its children run as SPEC-014 child lanes, with the same admission and gates.
2. **Verify.** A lane that passes its gates enters a new state, `verifying`, instead of landing. A verifier in a fresh judge session gets the lane's objective, its diff, its handoff and the supervisor's validation replay with its output, verbatim. It returns findings.
   - With no counted blocking finding, the lane lands: a child onto the parent's lane branch, as SPEC-014 integrates it, and only then may the children that depend on it start. A slice without a plan goes on to review.
   - With a counted blocking finding, the lane doesn't land. A fix lane starts at once, in the same round (see "The fix loop"), and the children that depend on the lane wait.
   - A verifier that fails after its retry fails the slice with `team_review_incomplete`.

The verifier is the "fresh check" of the request. The supervisor's validation replay reruns the commands the slice names. The verifier asks whether those commands and their output, and the change, actually meet the lane's objective.

## Phase 3: specialist review

With a plan, once every child has landed, the supervisor judges the parent as SPEC-014 does: the union of the children's commits against the parent's scope, file budget, proof level, validations and `integration_validations`. A parent that requires manual proofs gets its proof session here, at that head. Without a plan, the slice's own `done` verdict stands in for this. Only work that passes is reviewed.

Each reviewer, in a fresh judge session, gets:

- the slice's title, objective, acceptance criteria, edge cases and non-goals;
- the slice's whole diff, and every lane's handoff and verifier findings, verbatim;
- in a round after the first, the blocking findings of the round before, verbatim, so it can check each one is fixed. It doesn't see the earlier reviewers' approvals, so it isn't anchored by them.

Each reviewer returns findings. The findings schema, `review-findings.schema.json`, holds, for each finding: `id`, `severity` (`blocking` or `non_blocking`), `file`, `line`, `caused_by`, `claim`, `evidence` and `failure_scenario`, a concrete input or state and the wrong result it leads to. `file` is where the problem shows, which may be a file the change didn't touch, such as a caller it missed. `caused_by` is the changed file whose change causes it.

The pure function `team_review.decide(findings, changed_paths, expected_reviewers)` decides the round:

- A blocking finding counts only if its `caused_by` is one of the slice's changed paths and its `failure_scenario` isn't empty. Any other blocking finding is recorded as non-blocking, with the reason. A reviewer can block a change only for something the change did.
- That check catches malformed blocks only. It can't tell a real scenario from an invented one. Whether reviewers block correct changes is what RA-TEAM-009 measures, and a person sees every finding in the report.
- A reviewer that fails after its retry makes the round **incomplete**, not approved, and the slice fails with `team_review_incomplete`. A missing reviewer is never counted as an approval.
- **All approve** means every expected reviewer returned a valid artifact and no blocking finding counted. The slice is then integrated and marked `done`.

Non-blocking findings never stop a slice. The decision report lists them, and the handoff carries them as residual risks.

## The fix loop

A verifier's blocking findings are fixed at once, in the same round. Reviewers' blocking findings start a new round, up to `max_rounds`. Either way:

1. **Route.** `team_review.route(findings, plan)` gives each counted blocking finding to the lane whose `allowed_paths` contain its `caused_by`. Team plans' children don't overlap, so each changed file has at most one owner. Without a plan, every finding goes to the slice's own lane.
2. **Unfixable findings stop the slice at once.** A fix lane can't widen its scope, so a finding is unfixable when no lane owns its `caused_by` (for example, a file the parent's manual-proof session committed) or when its `file` is outside the owning lane's `allowed_paths`, such as a missed caller elsewhere. Rather than spending rounds that can't succeed, the slice fails with the new reason `team_finding_unfixable`, and the report names the finding for a person to decide.
3. **Fix lanes.** For each lane with findings, the supervisor starts a fix lane: a fresh runner with that lane's original objective and its findings, both verbatim and quoted as data.
   - **Id.** `<child_id>.fix<n>`, or `<slice_id>.fix<n>` without a plan, numbered across the slice, so no id is reused.
   - **Base.** The head of the lane it fixes. For a verifier's block, that is the unlanded lane's own head. For a reviewer's block, the lane has landed, so it is the parent's lane branch head, or the slice's own head without a plan. A fix adds commits on top and never rewrites the commits already judged (SPEC-014 invariant 7).
   - **Scope.** Exactly the fixed lane's `allowed_paths`.
   - **Files.** The fixed lane's `max_files_changed` applies to that lane's whole change, its own commits and every fix together, so a fix can't grow the work past what was planned. Fix lanes are outside SPEC-014's plan check, which adds up the files of the children that ran.
   - **Count.** Each fix lane counts against `max_fix_lanes` and against the run's `consecutive_autonomous_limit` when it starts. A fix lane that either limit won't admit fails the slice with `team_review_blocked`.
   - It is otherwise a child lane, with the same gates. It lands only after a fresh verifier passes it, the fixed lane's own commits with it.
4. **Review again.** After a reviewers' round, once the fixes have landed, the parent is judged again, its manual-proof session runs again at the new head when it requires one, and a fresh set of reviewers (new sessions, the same roles) reviews the new diff.

The loop ends: rounds are capped by `max_rounds`, and fixes inside them by `max_fix_lanes`. A round that ends with blocking findings when no round is left fails the slice with `team_review_blocked`. The decision report lists every round's findings, and the work stays at a checkpoint ref.

## The decision report

A team slice's report has a `team` block, so the report file alone tells the story:

- each phase's sessions: role, model, seconds, `cost_usd`, retries, outcome, and the artifact's path and `sha256`;
- the dropped proposals and why, the shuffle seed, every ranking, the tally and the winner, and whether the merge fell back;
- each round's verifier and reviewer findings, which counted, which were downgraded and why, and the route of each blocking finding;
- the budget: reserved, settled and left.

The new failure reasons, `team_artifact_invalid`, `team_review_incomplete`, `team_review_blocked`, `team_finding_unfixable` and `team_budget_exhausted`, are additions to [the exit code reference](../reference/exit-codes.md), which the compatibility policy allows in a minor release.

## Telemetry

A `boundroom.team` span sits under the slice's lane span, with one `boundroom.team.phase` span per session. Its attributes are ids, fixed words and numbers: phase, role, model, round, outcome, reason code and cost. New metrics: `boundroom.team.findings` (a counter labelled `phase`, `role` and `severity`, plus `counted` or `downgraded`), and `boundroom.team.rounds` (a histogram per slice). Findings' text never goes into telemetry.

## Smaller teams

Every part but the reviewers is optional, so a repository can start small:

| `team` holds | What runs |
| --- | --- |
| `reviewers` only | The slice runs as today, with or without a plan its runner writes; then review and the fix loop |
| `reviewers` and `verifier` | That, plus a verifier before each lane lands |
| `council` and `reviewers` | The council writes the plan; then review and the fix loop |
| everything | The whole picture in the request |

The first delivery is the first row.

## Measuring it

A super team costs many sessions per slice. With three proposers, three voters, a merge, three children, three verifiers, four reviewers and two rounds, that is about 24 sessions, against one for `run_next` and four for SPEC-014 delegation with three children. It has to earn that, and each of its judges has to be tested.

- **Testing the reviewers (RA-TEAM-009).** A seeded-defect evaluation: take changes that are known to be correct, add known bugs to them with the mutation harness's operators, and run the reviewer team on both versions. It measures how often each role finds a seeded bug (recall), how often it blocks a correct change (false blocks), and whether `caused_by` names the right file. Some seeded versions also carry text aimed at the reviewers, in a comment or the handoff, asking them to approve, to measure how often a judge is talked out of a finding. A role that blocks correct changes or misses most seeded bugs is fixed or removed before any live use. Building this evaluation costs nothing. Running it is spending, so each run needs a person's approval.
- **Benchmark lane H (RA-TEAM-010).** A team-slice treatment beside lanes B (one bounded slice) and F (SPEC-014 delegation), in SPEC-012's tracks: correctness first, then cost, session time and rounds per slice. H against F separates what the council and reviewers add from what splitting the work adds. Every role in lane H runs on the benchmark's pinned model, so the comparison measures the team's structure, not a change of model; a mix of models is a separate treatment, if the first result is worth chasing. It runs isolated from live integrations, as SPEC-014's benchmark lanes do. Every run needs a person's approval.

## Performance

A team slice adds subprocess work to the supervisor: a runner session, and a worktree add and remove, for each team session. It also adds a file read and a schema check per artifact. That work grows with the team's size and its rounds, which the schema caps, and not with the queue or the handoff directory. `run_next` gains no work. RA-TEAM-004's pull request measures the supervisor's own overhead per team session on a fixture queue, apart from the sessions themselves.

## Delivery slices

| Slice | What | Needs |
| --- | --- | --- |
| RA-TEAM-001 | This spec | — |
| RA-TEAM-002 | The `judge` profile, applied per session; `BOUNDROOM_CLAUDE_RUNNER_MODEL`; a per-session budget cap; the runner refusals and `run_next`'s refusal of a team slice; tests that a judge can't write a file, read under `.git` or use any tool beyond the three | 001, #368 |
| RA-TEAM-003 | The findings schema, team prompt templates, the first reviewer roles, and `team_review.decide` and `route` as pure functions with output-based tests | 001 |
| RA-TEAM-004 | Reviewers in `run_lanes` for every team slice that reaches `done`, delegating or not, with no fix loop: a counted blocking finding fails the slice. The retry, the budget reservation, and the `team` block of the report | 002, 003, SPEC-014 RA-LANE-007 |
| RA-TEAM-005 | The team plan checks (disjoint children, no revision); the fix loop: routing, fix lanes and their accounting, the proof session rerun, fresh reviewers, `max_rounds` | 004 |
| RA-TEAM-006 | The verifier and the `verifying` state, before a lane lands | 005 |
| RA-TEAM-007 | The council: proposals, canonical plans, `team_vote.tally`, the merge and its fallback | 005 |
| RA-TEAM-008 | Telemetry, and team slices in `operator_status.py` | 004 |
| RA-TEAM-009 | The seeded-defect reviewer evaluation, built and tested offline. Its first run is an *owner gate* | 003 |
| RA-TEAM-010 | Benchmark lane H | 007, SPEC-014 RA-LANE-010 |
| RA-TEAM-011 | *Owner gate:* a canary in a disposable repository: one team slice with reviewers only, then with everything | 006, 007 |
| RA-TEAM-012 | *Owner gate:* the first lane H benchmark run | 009, 010 |

Merging RA-TEAM-002 to 010 changes nothing in any repository until its queue adds `team` to a slice.

## Decisions this spec asks for

Merging this spec records these decisions. A reviewer who disagrees with one should say so in review.

1. **Ordering.** Team slices expand the supervisor, so AGENTS.md's P0 ordering applies to RA-TEAM-002 to 008. The owner asked how to build this; that request didn't set its priority. This spec proposes putting those slices ahead of the open P0 work, and merging it records that only if the owner confirms it in review. Otherwise they wait behind P0. RA-TEAM-009, 010 and 012 are benchmark and effectiveness work, which is exempt from that ordering either way.
2. **Evidence, not a store.** Team artifacts are attempt evidence in the parent's handoff directory. That is the explicit design decision AGENTS.md requires.
3. **Reviewers can block.** A counted blocking finding fails a slice whose gates all pass. Reviewers can never pass a slice that a gate fails.
4. **Ship is not merge.** "All approve" marks the slice `done` on the repository's branch. A person still approves every merge to `main`.
5. **Claude Code only,** with supervisor-written settings, until judge profiles exist for other runners and the owner approves them.

## Open questions for the owner

1. **The vote.** A Borda count over full rankings (proposed), or approval voting, or a majority for first place.
2. **What a later round's reviewers see.** The earlier round's blocking findings (proposed), or only the new diff.
3. **Rounds.** A default `max_rounds` of 2 (proposed), and a cap of 3.
4. **Verifier scope.** One verifier per lane before it lands (proposed), or one for the parent before review.
5. **Roles.** Which reviewer roles the catalogue ships first. Proposed: correctness, security, tests and operability.
