# SPEC-018: consumer updates to new releases, opt-in by the consumer's owner

Status: **proposed, not implemented** (2026-12-07), in the pull request that adds it. Nothing in this spec exists yet, and nothing in it changes a consumer. Merging that pull request, with a person's approving review, accepts the plan and the decisions listed under "Decisions this spec asks for". Each delivery slice below is still its own pull request with its own approval. A slice marked *owner gate* needs a person's decision before the agent starts it.

Related: [SPEC-002](agent-plugin.md) (the plugin is a front end), [SPEC-005](boundroom-rename.md) (the two lock names), [SPEC-008](plugin-settings.md) (settings you can see), [SPEC-009](enterprise-readiness.md) (the compatibility policy), [the sync and import contracts](../workflows/boundroom.md#sync-contract), [upgrading and rolling back](../workflows/upgrading.md), [the control map](../compliance/controls.md), and pull request #384 (`--status --desired latest`).

## The request

The owner asked (2026-12-07) for consumers to update to new Boundroom releases automatically, where installing an update automatically is an explicit opt-in by the consumer's owner.

## Today

- **Releases.** A person creates each `vMAJOR.MINOR.PATCH` tag on a commit already on `main`. `release.yml` reruns the gate and publishes the archive, its `.sha256`, an SBOM and signed build provenance. Releases come quickly: v0.7.0, v0.7.1 and v0.7.2 were published within about 27 hours (2026-12-03 to 2026-12-04), and each patch fixed something a consumer could hit after syncing the release before it.
- **Consumers.** Owlory and Gymphant hold a synced copy at the commit their lock pins (`automation/boundroom.lock`, or `automation/repo-automation.lock` in a consumer that adopted before 0.3.0). A consumer moves to a new release only when a person asks. Someone runs `Tools/boundroom-sync.sh --check` and `--sync` from a checkout of the tag, sets the lock's `commit` and `imported_at`, and opens a pull request that the consumer's owner approves and merges. AGENTS.md says so outright: "Automatic consumer updates, including Owlory, are not implemented. Every sync starts from a person's request."
- **Staleness.** Nothing tells a consumer it is behind. Pull request #384, not merged yet, adds `--status --desired latest`: it resolves the newest release tag in the Boundroom checkout, prints the pinned update commands, and exits 1 when the consumer is behind. It exits 1 for every other problem too, such as a missing target, an unreadable lock, drift or a dirty worktree. A scheduled job can't tell "behind" from "broken" by its exit code alone.
- **The plugin.** Each person installs the plugin from a marketplace pinned to a tag, for example `claude plugin marketplace add raelldottin/boundroom@v0.8.0`. Claude Code records that in `~/.claude/settings.json` as `extraKnownMarketplaces.boundroom.source.ref`. In practice this pin blocked an update until someone edited it by hand. The plugin is skills only. It has no hooks and can't change a person's settings.
- **A word with a history.** The sync script once had an `--auto-update` mode. It wrote outward, from a consumer into the canonical repository, and once resolved to deleting 1,937 lines of committed work. It was removed, and no flag brings it back. This spec is about the inward direction only, and it adds no flag by that name.

## Terms

- **Update job.** A scheduled workflow that the consumer owns, in the consumer's own CI. It runs no model and no slice. It is deterministic code.
- **Update policy.** The consumer's committed file `automation/boundroom-update.json`, which sets the level and its conditions.
- **Sync pull request.** A pull request in the consumer whose only changes are the sync script's result at a release's full commit SHA, plus the lock's `commit` and `imported_at`.
- **Standing approval.** At level 3, the consumer owner's recorded, time-limited and revocable approval to merge sync pull requests that meet the policy's conditions, given once instead of per pull request.

## What stays true

1. **Off unless the consumer's owner turns it on.** With no update policy, nothing is automatic, which is level 0. Every higher level is set by a reviewed change in the consumer, approved by its owner. A Boundroom release can't set or raise a level: the sync refuses to write the update policy, as it refuses the lock (invariant 7).
2. **Released tags only.** The job installs only a `vMAJOR.MINOR.PATCH` tag, with no prerelease suffix. The tag's commit must be on Boundroom's `origin/main`, the release must be published with a valid attestation from `release.yml`, and the archive must match its `.sha256`. It never installs a branch, an untagged commit, or a release up to v0.4.0, which has no attestation.
3. **Full-SHA pins.** The job resolves the tag to its full commit SHA once, then uses that SHA for `--check`, `--sync` and the lock. A tag that moves between two runs doesn't change what one run installs.
4. **The sync script is the only path.** Files reach the consumer only through `Tools/boundroom-sync.sh --sync`, with every protection on. The job never uses `--allow-unverified-source`, never skips the quality gate, and never writes a manifest-owned file itself.
5. **Always a pull request.** Every update lands through a pull request against the consumer's default branch, from a new branch. The job never pushes to the default branch and never force-pushes any branch, its own included.
6. **No bypass.** The job never uses an admin override, a ruleset bypass or a hook skip. It never approves a pull request, its own or another's. When a consumer's rules require a person's approving review, a person approves, at every level.
7. **The lock's other fields stay put.** The job changes the lock's `commit` and `imported_at` only, in the format the file already uses. It never changes `remote`, `repository` or any other field, and never touches the update policy, the queue, handoffs, proofs, the Makefile, hooks or workflows.
8. **Every action names its actor.** The job acts as the consumer's own GitHub App, never as a person and never as `boundroom-agent[bot]`. Its commits, pull requests, comments, issues and merges carry that identity and link the workflow run that made them.
9. **One open sync pull request at a time** per consumer. A newer release supersedes an older open one, as described under "Concurrency".
10. **Report, never force.** On any failure the job stops, says why in a fixed reason code, and changes nothing it can't undo by closing a pull request.
11. **Kill switches.** The consumer's owner can stop the job at once without a code change (see "Kill switches"). Lowering the level, or deleting the policy, takes effect on the next run.
12. **The job can't approve its own change.** A sync pull request that changes the update job's code, the workflow template or the update policy schema is never merged at level 3. A person approves it.
13. **Boundroom's own controls don't change.** A person still creates every release tag. Nothing in this spec merges into Boundroom's `main`, creates a tag or edits a release.

## The levels

All levels are off by default. A higher level does everything the levels below it do.

| Level | Name | What runs | What it changes |
| --- | --- | --- | --- |
| 0 | off (default) | Nothing on a schedule. `--status --desired latest` reports staleness when someone runs it. | Nothing |
| 1 | notify | The update job runs read-only status on its schedule and reports a stale pin. | One issue in the consumer, opened, updated or closed. No file changes. |
| 2 | propose | The job checks, syncs from the latest release's full SHA, sets the lock's two fields, and opens a sync pull request. | A branch and a pull request. It never merges. |
| 3 | auto-install | At level 2, and the job also merges a sync pull request that meets every condition, after the consumer's required checks pass, without a per-pull-request approval. | A merge to the default branch, under a standing approval |

### Level 1: notify

The job runs `--status --json --desired latest` (RA-UPD-002) against the consumer's checkout. When the consumer is behind, it opens one issue titled "Boundroom vX.Y.Z is available (this repository pins vA.B.C)", or updates the issue already open. The issue lists every release in between, links each one's notes, marks the ones whose notes have a "Consumer action" or "Removed" section, and prints the update and rollback commands from `--status`. When the consumer is current, the job closes the issue. Any other attention code from `--status`, such as an unreadable lock or drift, goes into the issue as a separate finding, because it needs a person whatever the release.

A check run on the default branch would be an alternative to an issue. The issue is proposed because it needs no `checks: write` permission and doesn't make a red mark on unrelated commits.

### Level 2: propose

When the consumer is behind, the job:

1. resolves the latest release, verifies it (invariant 2), and takes its full SHA;
2. runs `--check`, then `--sync`, from a Boundroom checkout detached at that SHA, with `--pin <sha>`, `--expect-remote https://github.com/raelldottin/boundroom.git` and the policy's `omit` list, in a job without write credentials (see "Two jobs");
3. sets the lock's `commit` to that SHA and `imported_at` to the import time, and nothing else;
4. runs the consumer's own check named in the policy, such as Owlory's `make repo-automation-check`;
5. commits exactly that result on the branch `boundroom-update/<tag>`, and opens a pull request titled "Sync Boundroom <tag> (from <old tag or commit>)".

The pull request body records the tag, its full SHA, the previous pin, the release range with each release's notes linked, the attestation and checksum results, the quality gate's result, the workflow run URL and the actor. It carries the label `boundroom-update`. Merging it is the consumer owner's decision, as it is today.

### Level 3: auto-install

At level 3, the job also merges a sync pull request that it opened when every condition below holds. It checks them again immediately before the merge, and merges with `gh pr merge <number> --match-head-commit <sha>` using a merge method the consumer allows. If any condition fails, the pull request stays open as a level 2 pull request, labelled with the reason, for a person to decide.

The conditions are one pure function, `update_policy.auto_install_decision(policy, range, pull_request, repository, now)`, which returns `merge` or a list of reason codes. Its tests are output-based, and each condition has a test that fails when the condition is removed.

| Condition | Default | Reason code when it fails |
| --- | --- | --- |
| The policy's standing approval is valid: it names a person, was merged through a pull request that person approved or merged, wasn't authored by the job's identity, and hasn't expired | Required | `approval_unverified`, `approval_expired` |
| The current pin is itself a release's commit. A hand-picked commit means a person is managing the pin. | Required | `pin_not_a_release` |
| Every release from the pin to the target is a bump the policy allows: patch only, unless the policy adds minor. A major release, or any prerelease, is never auto-installed. | patch | `bump_not_allowed` |
| No release in the range has a "Consumer action" section in its notes. That marks a release whose upgrade guide says "What to do". | Required | `consumer_action_required` |
| No release in the range has a "Removed" section in its notes | Required | `removal_in_range` |
| No release in the range is older than the "Consumer action" convention (RA-UPD-004), since an older release can't say whether it needs action | Required | `release_unclassified` |
| The cool-off has passed since the target release was published | 72 hours | `cool_off` |
| No release in the range was withdrawn (see open decision 6) | Required | `release_withdrawn` |
| The pull request's head is the job's own commit, with no other commits and no other pusher | Required | `head_not_job_commit` |
| The change doesn't touch the update job's own files, the workflow template or the policy schema (invariant 12) | Required | `updater_changed` |
| The base branch has at least one required status check, every required check passed at the head, and GitHub reports the pull request mergeable without a bypass | Required | `no_required_checks`, `checks_not_green`, `not_mergeable` |
| The base branch's rules don't require an approving review. If they do, a person approves, and level 3 acts as level 2 there. | Required | `review_required` |
| No open `boundroom-update:failed` issue exists (see "Failure handling") | Required | `suspended` |
| No kill switch is set | Required | `kill_switch` |

A newer release during the cool-off becomes the target, with its own cool-off. When releases come often, as in early December, level 3 may wait for a quiet spell. The level 2 pull request is open the whole time, so a person can merge it sooner.

A security patch that restricts a behavior has a "Consumer action" section, so it waits for a person. Whether a security fix should be auto-installed anyway is open decision 3.

### Level 3 and "a person approves every merge"

Boundroom's change-management rule is that a person approves every change to what is released or deployed, per pull request, and that the author never approves. Level 3 departs from that on purpose. This spec takes it on directly:

- **Level 3 is a standing approval, not no approval.** The consumer's owner approves a class of change once: a sync pull request from a released, attested, gated Boundroom tag that meets every condition above. The approval is the reviewed pull request that sets `level` to `auto-install`. It records who approved, when, which bumps, and when it expires. In ITIL and SOC 2 practice this is a pre-approved **standard change**. Whether an auditor accepts it for a given organization is that organization's call, not this spec's.
- **It is recorded and revocable.** The policy file's history and its pull request's review are the record. The owner revokes it by lowering the level in a pull request, or at once with a kill switch. It expires on its own, after at most 180 days by default (open decision 2), so it gets reviewed again.
- **It only works where the rules allow it.** If a consumer's branch rules require an approving review, the job can't merge without bypassing them, and it never bypasses (invariant 6). Level 3 is then impossible by construction, and the job reports `review_required`. A consumer that wants level 3 must hold its change-management controls in a way that allows a standard change.
- **Repositories under per-merge approval controls must not enable it** unless their own control map lists the standard change and its conditions. Boundroom is not a consumer of itself, so level 3 never applies to Boundroom's `main`. Its ruleset requires a code owner's approval with no bypass, and that stays.
- **Release tagging stays a person's action.** Level 3 automates only the consumer's merge of an already published release. The release itself, and its patch-or-minor number, which decides what level 3 may install, are still a person's decision in Boundroom.

## The update policy

The consumer commits `automation/boundroom-update.json`. Its schema, `automation/schemas/boundroom-update.schema.json`, ships with Boundroom. The file itself is the consumer's.

```json
{
  "version": 1,
  "level": "propose",
  "source": {
    "repository": "raelldottin/boundroom",
    "remote": "https://github.com/raelldottin/boundroom.git"
  },
  "base_branch": "main",
  "omit": ["benchmark"],
  "consumer_check": "make repo-automation-check",
  "auto_install": {
    "allow": ["patch"],
    "cool_off_hours": 72,
    "approved_by": "consumer-owner-login",
    "approved_on": "2026-12-07",
    "expires_on": "2027-06-05"
  }
}
```

- `level` is `off`, `notify`, `propose` or `auto-install`. A missing file means `off`.
- `source` must match the lock's `remote` and `repository`. A mismatch stops the job with `source_mismatch`, because the lock's remote is the consumer owner's to change (SPEC-005).
- `auto_install` is required when `level` is `auto-install`, and ignored at lower levels, so stepping down is a one-word change. `allow` holds `patch`, or `patch` and `minor`. `cool_off_hours` is at least 24. `expires_on` is at most 180 days after `approved_on`.
- `approved_by` names the person whose approval the job verifies through the GitHub API, as the first condition in the table says. A policy the job can't verify acts as level 2.
- The schedule isn't in the file. It lives in the consumer's workflow, which the consumer's owner reviews like any other workflow change.

The sync must never write this file. RA-UPD-003 adds `automation/boundroom-update.json` to the sync's forbidden destinations (protection 5) beside both lock names, with a test.

## Where it runs, and with what credentials

### In the consumer's own CI

Boundroom ships a workflow template, `automation/examples/boundroom-update.yml`, as a template entry. The sync copies it once and never overwrites it. The sync can't write `.github/`, so the template never becomes a workflow by itself. The consumer's owner copies it into `.github/workflows/` and picks the schedule, in a reviewed pull request. That pull request is the schedule's approval. The workflow pins every action to a full commit SHA, as Boundroom's own do.

The job's code ships as manifest-owned files under `automation/update/`, so a consumer runs the copy its lock pins, and a new release's copy runs only after its sync pull request merges. The job reads Boundroom over anonymous HTTPS: the repository is public. It uses no Boundroom-held credential, and Boundroom holds none for any consumer.

### Identity

- **Level 1** uses the workflow's `GITHUB_TOKEN` with `issues: write` and `contents: read`.
- **Levels 2 and 3** need a GitHub App that the consumer's owner creates and installs only on that consumer, for example `<consumer>-boundroom-update`. It needs `contents: write`, `pull_requests: write` and `issues: write`, read access to checks and statuses, and no administration permission. Its private key is an Actions secret in the consumer. The App is required because GitHub doesn't start workflow runs for events made with `GITHUB_TOKEN`, other than `workflow_dispatch` and `repository_dispatch`. A sync pull request opened with it would never run the consumer's required checks.
- Never a person's token. Never `boundroom-agent[bot]`, which is the agent's identity, is installed only on Boundroom, and should stay distinguishable from a scheduled job in the audit record.

### Two jobs

The update installs code from a newer release, and that code runs during the update: the sync script at the tag, and its quality gate, which runs Boundroom's test suite. So the workflow splits the run in two, as `release.yml` keeps its signing job apart from repository code:

1. **Prepare**, with `permissions: contents: read` and no secrets. It checks out the consumer at the default branch, clones Boundroom, and detaches at the release's full SHA. It installs the consumer's own runtime, so the sync's runtime check (protection 9) asks the right interpreter. It runs `--check` and `--sync`, the quality gate included, then the lock change and the consumer's check. Its output is a patch and a JSON summary, uploaded as run artifacts.
2. **Publish**, with the App token, running no code from the new release. It runs the update job's code from the consumer's default branch, the copy a person already merged. It downloads the release archive, verifies its attestation and checksum, and verifies the patch against it:
   - every added or changed file is a manifest destination and is byte for byte the file in the attested archive;
   - every deletion is under a destination the manifest marks `delete_stale`;
   - the lock's diff is exactly its `commit` and `imported_at`;
   - no consumer-owned path changed.

   Only then does it commit, push the branch and open the pull request, or merge at level 3.

The archive is byte for byte what `--sync` at that commit writes into an empty target ([Releases](../workflows/boundroom.md#releases)). So the publish job can check the prepare job's work without trusting it. Template entries a consumer already has are left alone by the sync, so they don't show up in the patch. An omitted component's files don't either.

### The quality gate on CI

The sync's protection 8 runs `make reusable-check` in the Boundroom checkout at the tag before any file is read. On CI that needs `uv` and Boundroom's development dependencies, and takes a few minutes. The job pays that only when the consumer is behind: status runs first, and a current consumer stops there. The gate always runs in full. If it fails in the consumer's CI after passing in `release.yml`, that's a real difference in environment, and the job reports it with `gate_failed`. It never retries with a waiver.

Accepting the release workflow's attested gate run in place of a rerun would need a new sync flag, its own design, and review as a change to a control. It's open decision 4, and nothing here depends on it.

### Concurrency

- The workflow sets a `concurrency` group with `cancel-in-progress: false`, so two runs never overlap.
- **One open sync pull request.** The job finds its open pull requests by label and author. If one is open for the latest release, it does nothing new.
- **Superseding.** If one is open for an older release and its head is still the job's own commit, the job opens the new one first, then closes the old one with a comment linking it. If a person has pushed to the old one, the job leaves it open, opens nothing, and reports `manual_changes_on_update_branch`.
- **A person's sync.** If any other open pull request changes the lock, the job assumes a person is syncing by hand, opens nothing, and reports `manual_sync_open`.

### Failure handling

| What fails | What the job does |
| --- | --- |
| Release verification: tag not on `main`, no attestation, checksum mismatch, prerelease | No pull request. Issue with `release_unverified`. |
| A sync refusal: dirty source, wrong origin, runtime dependency missing, a forbidden destination | No pull request. Issue quoting the refusal, `sync_refused`. |
| The quality gate at the tag | No pull request. Issue with the tail of the output, `gate_failed`. |
| The consumer's own check | No pull request. Issue, `consumer_check_failed`. |
| The publish job's patch verification | No pull request. Issue, `patch_unverified`. This would mean the prepare job wrote something the release doesn't hold. |
| The consumer's required checks on the pull request | The pull request stays open, labelled `boundroom-update:checks-failed`, with a comment naming the failing checks. Level 3 doesn't merge it. |
| A conflict, because the default branch changed Boundroom-owned files or the lock | Close the pull request with a comment, and regenerate it from the new base on the next run. Never force-push. |
| After a level 3 merge, the default branch's checks fail at the merge commit | Open a `boundroom-update:failed` issue, which suspends level 3 until a person closes it, and open a rollback pull request that syncs back to the previous pin by the same path. The rollback is never auto-merged. |

Each run uploads its JSON summary, with the level, the decision, the reason codes and the release range, as an artifact. It also writes the summary to the run's step summary. Those are run evidence, not a store, and no gate reads them.

### Kill switches

- **At once:** the consumer's Actions variable `BOUNDROOM_UPDATE=off`. The job reads it first and exits without writing anything. Disabling the workflow in GitHub also works, and lands in the audit log.
- **Level 3 only:** an open `boundroom-update:failed` issue suspends merging. A person can open one by hand.
- **By review:** lower `level` in the policy, or delete the file.
- **From Boundroom:** nothing can reach into a consumer, by design. A person can withdraw a release (open decision 6), and a withdrawn release is never proposed or installed.

## Plugin updates

The plugin is skills only. It can't change a person's Claude Code settings, and this spec doesn't add a hook, MCP server or background process to it. That would need a separate design decision (SPEC-002). Nothing installs a plugin update without the person's own setting.

What Claude Code supports today, from its documentation, checked 2026-12-07:

- **A tag `ref` stays on that tag.** "A marketplace added with a branch or tag `ref` updates to the latest commit of that ref." A Boundroom tag never moves, so a marketplace pinned to `v0.8.0` stays at v0.8.0 forever. Nothing follows the newest semver tag.
- **Auto-update is per marketplace and off for third-party marketplaces.** Setting `autoUpdate: true` on `extraKnownMarketplaces.boundroom` in a settings file turns it on. It runs in an interactive session, shortly after the first message. `DISABLE_AUTOUPDATER=1` and `DISABLE_UPDATES=1` turn the whole pass off. On a tag ref it does nothing useful, because the tag doesn't move.
- **No command changes a marketplace's ref.** The person edits `extraKnownMarketplaces.boundroom.source.ref` in the settings file that declares it, and Claude Code refetches a declared marketplace whose source changed. `claude plugin marketplace remove` uninstalls the marketplace's plugins and deletes their saved options. It's unconfirmed whether running `marketplace add` again with a new ref replaces the entry.
- **Update detection uses `version`.** `claude plugin update` replaces the cached copy only when the computed version changes. Boundroom's manifests carry the release number, so a new tag means a new version.

So this spec proposes two things:

1. **A read-only warning in `boundroom-status` (RA-UPD-010).** The skill compares the plugin's own manifest version with the release that the synced copy's lock pins. When the plugin is older, it says so and prints the exact edit: set `ref` to the new tag in the file that declares the marketplace, then run `claude plugin marketplace update boundroom` and `claude plugin update boundroom@boundroom`. The comparison is local and needs no network. Comparing with the newest release on GitHub would need a network call from a read-only skill, so it runs only when the person asks.
2. **Document the person's own opt-in (RA-UPD-010),** in the upgrading guide's step 5: pin a tag and update by hand, which is the default. Following new releases automatically would need a ref that moves to each release, together with `autoUpdate: true`. Boundroom has no such ref. Installing from `main` would follow untagged commits, which SPEC-002 rules out. Open decision 7 asks whether to add a `release` branch, which only `release.yml` may move, to each new tag's commit. Until the owner decides, the person's opt-in is the hand edit above.

Codex and Hermes are out of scope here. Hermes requires a full commit SHA as `--ref`, so it has nothing to follow.

## Proposed AGENTS.md changes

This pull request doesn't edit AGENTS.md. These texts are proposed, and each lands in the slice named, with the owner's approval.

1. **Consumer Repositories, replacing "Automatic consumer updates, including Owlory, are not implemented. Every sync starts from a person's request."** (RA-UPD-008):

   > Automatic consumer updates follow SPEC-018 (`docs/architecture/consumer-auto-update.md`). A consumer gets them only at the level its owner set in its `automation/boundroom-update.json`, through a reviewed change in that consumer. With no such file, every sync starts from a person's request. The update job is the consumer's own scheduled workflow, under the consumer's own GitHub App: it is not the agent, and the agent never acts as it or holds its key. The job reaches the consumer only through the sync script and a pull request, and sets only the lock's `commit` and `imported_at`.

2. **Merging a sync pull request, a new last paragraph** (RA-UPD-009):

   > A consumer at SPEC-018 level 3 has given a standing approval, recorded in its update policy, for its update job to merge sync pull requests that meet that spec's conditions. Only the job merges under it. The agent never merges a sync pull request on the strength of a standing approval, and it never sets or raises a consumer's level.

3. **Agent Authority and Human Approval, under "A person must approve":** (RA-UPD-008):

   > - **a consumer's update level, its schedule, and a standing approval to auto-install (SPEC-018).** The consumer's owner approves each as a reviewed change in that consumer. Level 3 is a separate approval from levels 1 and 2.

4. **Consumer Repositories, what the agent may do** (RA-UPD-008, open decision 5). Either add:

   > An agent MAY open a pull request in a consumer that adds the SPEC-018 update workflow and an update policy at level `off`, `notify` or `propose`, after the consumer's owner asks for it. It MUST NOT propose level `auto-install`; the consumer's owner writes that change.

   or leave the rule as it is, so that the consumer's owner adds the workflow and the policy.

## Proposed control map changes

This pull request doesn't edit the control map either. RA-UPD-008 adds a section "Consumer updates (SPEC-018): SOC 2 CC8.1" with these rows:

| Control | Status | Evidence |
| --- | --- | --- |
| A consumer's update policy can't be written by a sync | Enforced: protection 5 lists `automation/boundroom-update.json` | `test_boundroom_sync.py` |
| A consumer updates automatically only at the level its owner set by a reviewed change | Process in the consumer; the job reads the policy from the default branch only | The policy's history and its pull request review |
| A level 3 merge happens only under a verified, unexpired standing approval and every condition | Enforced by the update job; each condition has a test | `test_update_policy.py`, each run's JSON summary |
| The update job installs only attested releases, verified against the archive | Enforced by the publish job | Each run's summary, `gh attestation verify` |
| Boundroom's `main` gets no standing approval, and a person creates every tag | Enforced: `main` ruleset, release-tag ruleset (unchanged) | Ruleset configuration |

And one line under "What this page can and can't claim": a consumer that enables level 3 records the standard change in its own control map, and nothing here attests that an auditor accepts it.

## Measuring it

What you don't measure regresses. Every metric below comes from GitHub data that already exists, computed by a read-only script, `Tools/update_metrics.py` (RA-UPD-011). It reads release publish times, the lock's history in each consumer, and the job's labelled pull requests and issues. It writes a report and stores nothing.

- **Time to adopt.** For each release and consumer, the time from the release being published to a merge on the consumer's default branch whose lock pins that release's commit. It's reported as a median and a 90th percentile per level. The baseline is computed from today's lock histories before any level ships, so the change is measured against the manual process.
- **Days behind.** For each consumer, the days in a period when its pin was behind the newest release.
- **Failed-update rate.** Sync pull requests whose required checks failed, over sync pull requests opened. It's reported per release, so a bad release shows up across consumers.
- **Refusal mix.** The count of each reason code. A spike in `gate_failed` or `patch_unverified` is a defect to chase, not noise.
- **Auto-install regret.** Level 3 merges followed within 7 days by a `boundroom-update:failed` issue, a rollback or a fix by a person. This is the number that says whether the conditions are safe. The proposed bar for keeping level 3 available is zero regrets in the first 20 auto-installs across consumers.

### Testing the tests

- `auto_install_decision`, the patch verifier and the lock writer are pure functions with output-based tests, and they're run under the mutation harness ([mutation testing](../reference/mutation-testing.md)). Every surviving mutant is either killed by a new test or recorded with a reason.
- **A seeded-bad-release canary (RA-UPD-007)** in disposable repositories: a Boundroom fork that publishes bad releases, and a consumer fixture that runs the job against each one. The bad releases are a tag off `main`, a release with no attestation, a tampered archive, a gate-failing tag, a release with a "Removed" section, a minor at a patch-only policy, a release inside its cool-off, and a release that changes the updater. The canary passes only if each one is refused with the expected reason code, and a good release goes through.

## Performance

None of this runs on the supervisor's paths. RA-UPD-002 adds `--json` to the sync script's `--status`, which reads what `--status` already reads. The update job's cost is the consumer's CI time. It's one status run when the consumer is current, and the quality gate plus a sync when it is behind, which grows with Boundroom's test suite and not with the consumer's queue.

## Delivery slices

| Slice | What | Needs |
| --- | --- | --- |
| RA-UPD-001 | This spec | — |
| RA-UPD-002 | `--status --json`: one versioned object with `behind`, the latest release and its SHA, the release range, and the attention codes, so a job can tell behind from broken. It builds on #384. Tests for each code. | #384 |
| RA-UPD-003 | The update policy schema and validator; `automation/boundroom-update.json` added to the sync's forbidden destinations, with a test | 001 |
| RA-UPD-004 | The "Consumer action" section in `CHANGELOG.md`, which `Tools/changelog_section.py` reads, and a test that the section is there exactly when the upgrade guide's entry for that release says "What to do". The release range reader. `update_policy.auto_install_decision` as a pure function, with mutation testing. | 003 |
| RA-UPD-005 | The update job for level 1, as code and a workflow template, with a dry-run mode that prints the issue it would write. No schedule is enabled anywhere. | 002, 003 |
| RA-UPD-006 | Level 2: the two jobs, the patch verifier against the attested archive, the lock writer, superseding, and failure handling | 004, 005 |
| RA-UPD-007 | *Owner gate* (a schedule, and Actions minutes in disposable repositories): the seeded-bad-release canary | 006 |
| RA-UPD-008 | *Owner gate:* AGENTS.md changes 1, 3 and 4 and the control map section; then level 1, followed by level 2, in Owlory and then Gymphant, each enabled by that consumer's owner through a reviewed pull request, with that consumer's App | 007 |
| RA-UPD-009 | Level 3: the merge path, approval verification, branch rule detection, suspension, the rollback pull request, and AGENTS.md change 2 | 008 |
| RA-UPD-010 | The plugin: the read-only staleness warning in `boundroom-status`, and the person's opt-in documented in the upgrading guide | 001 |
| RA-UPD-011 | `Tools/update_metrics.py`, and the baseline from today's lock histories | 001 |
| RA-UPD-012 | *Owner gate:* level 3 in one consumer, set by its owner, after 20 level 2 pull requests with no `patch_unverified` | 009, 011 |
| RA-UPD-013 | *Owner gate,* only if open decision 7 is yes: a `release` branch that `release.yml` moves to each release, with a ruleset that only that workflow can pass | — |

Merging RA-UPD-002 to 006, 010 and 011 changes nothing in any consumer. Each piece stays inert until a consumer's owner adds the workflow and a policy.

**Approvals this needs before it can act.** Under AGENTS.md, a schedule is a person's approval, and so is merging into a consumer. So no slice that runs the job on a schedule ships until the owner approves that schedule (RA-UPD-007 and RA-UPD-008). No auto-merge ships until the owner approves the AGENTS.md change that allows it, and a consumer's owner sets level 3 (RA-UPD-009 and RA-UPD-012). Until then, the delivered code can only run by hand, in dry-run or against disposable repositories.

## Decisions this spec asks for

Merging this spec records these decisions. A reviewer who disagrees with one should say so in review.

1. **Ordering.** This is consumer adoption work, which the roadmap puts at P1, behind the P0 gate. The owner's request didn't set its priority. This spec proposes doing RA-UPD-002 to 006, 010 and 011 now, because they're small, inert until a consumer opts in, and they don't expand the supervisor. Merging records that only if the owner confirms it in review. Otherwise they wait behind P0.
2. **The levels and their default.** Four levels, all off by default, each set by a reviewed change in the consumer, and level 3 as a separate, time-limited standing approval.
3. **The policy is a new consumer-owned file, not the lock.** The lock stays as it is, and agents and the job change only its `commit` and `imported_at`. The update policy holds no task, queue or memory state, so it isn't a store of record in AGENTS.md's sense. It's configuration, like the queue's `policy` block.
4. **The job is not the agent.** It runs no model, under the consumer's own App.

## Open decisions for the owner

1. **Cool-off.** 72 hours after the release is published (proposed), with a floor of 24. December's three releases in about 27 hours argue against anything shorter.
2. **How long a standing approval lasts.** At most 180 days (proposed), or no expiry.
3. **Security fixes.** Whether a patch with a "Consumer action" section that is marked as a security fix may be auto-installed. Proposed: no, a person approves it, and level 2 opens it at once.
4. **The gate on CI.** Always rerun `make reusable-check` at the tag in the consumer's CI (proposed), or design a sync flag that accepts `release.yml`'s attested gate run instead, as a reviewed change to protection 8.
5. **Who adds the workflow to a consumer.** The consumer's owner by hand (today's rule), or the agent through a pull request at level 2 or lower (proposed AGENTS.md change 4). Either way, `boundroom-agent` is installed only on Boundroom. Adding a consumer to its installation is the owner's choice.
6. **Withdrawing a release.** How a person marks a published release "do not install". Proposed: a person marks it pre-release on GitHub, and the job treats a pre-release as withdrawn. Releases stay immutable, and agents never edit one.
7. **Following releases in the plugin.** Whether to add a `release` branch that only `release.yml` moves to each new tag, so a person who sets `ref` to `release` and `autoUpdate: true` follows releases (RA-UPD-013). Or keep tag pins and the staleness warning only (proposed for now).
8. **Minor releases at level 3.** Patch only by default, with `minor` as an opt-in in the policy (proposed). Or never minor before 1.0.
