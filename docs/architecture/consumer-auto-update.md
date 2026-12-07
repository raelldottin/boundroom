# SPEC-018: consumer updates to new releases, opt-in by the consumer's owner

Status: **proposed, not implemented.** Proposed in pull request #385, merged 2026-12-07 as `f85dda2`. Revised the same day after an independent review found four blocking and sixteen should-fix problems; "Revisions" at the end lists what changed. Nothing in this spec exists yet, and nothing in it changes a consumer. Each delivery slice below is still its own pull request with its own approval. A slice marked *owner gate* needs a person's decision before the agent starts it.

Related: [SPEC-002](agent-plugin.md) (the plugin is a front end), [SPEC-005](boundroom-rename.md) (the two lock names), [SPEC-008](plugin-settings.md) (settings you can see), [SPEC-009](enterprise-readiness.md) (the compatibility policy), [the sync and import contracts](../workflows/boundroom.md#sync-contract), [upgrading and rolling back](../workflows/upgrading.md), [the control map](../compliance/controls.md), and pull request #384 (`--status --desired latest`).

## The request

The owner asked (2026-12-07) for consumers to update to new Boundroom releases automatically, where installing an update automatically is an explicit opt-in by the consumer's owner.

## Today

- **Releases.** A person creates each `vMAJOR.MINOR.PATCH` tag on a commit already on `main`. `release.yml` reruns the gate and publishes the archive, its `.sha256`, an SBOM and signed build provenance. Releases come quickly: v0.7.0, v0.7.1 and v0.7.2 were published within about 27 hours (2026-12-03 to 2026-12-04), each patch fixing something a consumer could hit after syncing the release before it, and v0.8.0, a minor, followed about two days later (2026-12-07 01:41Z). No release is immutable: every one reports `immutable: false`, so anyone with `contents: write` on Boundroom, `boundroom-agent[bot]` included, can replace a release's assets or edit its notes and flags.
- **Consumers.** Owlory and Gymphant hold a synced copy at the commit their lock pins (`automation/boundroom.lock`, or `automation/repo-automation.lock` in a consumer that adopted before 0.3.0). A consumer moves to a new release only when a person asks. Someone runs `Tools/boundroom-sync.sh --check` and `--sync` from a checkout of the tag, sets the lock's `commit` and `imported_at`, and opens a pull request that the consumer's owner approves and merges. AGENTS.md says so outright: "Automatic consumer updates, including Owlory, are not implemented. Every sync starts from a person's request."
- **The consumers' rules (read 2026-12-07 through the rules API).** Both default branches are covered by an organization ruleset that requires a pull request with no approving review and forbids deletion and force-push. Owlory's default branch has no required status check. Gymphant's has one, "Architecture + domain tests", pinned to the GitHub Actions integration. It runs on a macOS runner and doesn't run any Boundroom check. Owlory's `make repo-automation-check` runs `--check --pin` against a Boundroom checkout at a path its Makefile sets for the owner's machine, so on CI it needs that path pointed at a clone.
- **Staleness.** `--status --desired latest` (#384, merged 2026-12-07, in no release yet) resolves the highest `vMAJOR.MINOR.PATCH` tag already fetched into the Boundroom checkout, prereleases left out, and prints the pinned update commands. It flags a tag that isn't on the checkout's `origin/main`, and a checkout that has no `origin/main` to check against. It reads tags only, so it doesn't know whether a release was ever published for the tag, or whether that release is marked pre-release. It exits 1 when anything needs attention, behind or not: drift, an unreadable lock or a dirty worktree. It exits 2 when the script refuses, as for any `SyncError`. A scheduled job can't tell "behind" from "broken" by its exit code alone.
- **The plugin.** Each person installs the plugin from a marketplace pinned to a tag, for example `claude plugin marketplace add raelldottin/boundroom@v0.8.0`. On the owner's machine, Claude Code recorded that in `~/.claude/settings.json` as `extraKnownMarketplaces.boundroom.source.ref`. In practice this pin blocked an update until someone edited it by hand. The plugin is skills only. It has no hooks and can't change a person's settings.
- **A word with a history.** The sync script once had an `--auto-update` mode. It wrote outward, from a consumer into the canonical repository, and once resolved to deleting 1,937 lines of committed work. It was removed, and no flag brings it back. This spec is about the inward direction only, and it adds no flag by that name.

## Terms

- **Update job.** A scheduled workflow that the consumer owns, in the consumer's own CI. It runs no model and no slice. It is deterministic code.
- **Update policy.** The consumer's committed file `automation/boundroom-update.json`, which sets the level and its conditions.
- **Sync pull request.** A pull request in the consumer whose only changes are the sync script's result at a release's full commit SHA, plus the lock's `commit` and `imported_at`.
- **Standing approval.** At level 3, the consumer owner's recorded, time-limited and revocable approval to merge sync pull requests that meet the policy's conditions, given once instead of per pull request.
- **Candidate release.** A release the job may act on, as defined under "Choosing the target".
- **The verifier.** The publish job's check of a proposed change against the attested archive, under "Two jobs". It runs only code from the consumer's default branch.

## What the design trusts

A design like this is only as strong as the parts it can't check. These are stated first, so every control below can be read against them.

- **The trust roots are Boundroom's rulesets.** The `main` ruleset makes a person approve every change, and the release-tag ruleset lets only the admin role create a tag. The build attestation proves that an archive was built by `release.yml` from the tag's commit on a GitHub-hosted runner. Against a release that is malicious but genuine, one that went through review and was tagged, it proves nothing. Against that case the controls are the minimum age, the cool-off, withdrawal, the level 3 conditions and the consumer's own required checks, and none of them is complete.
- **The new release's code runs in the consumer's CI at level 2 and up.** The sync's quality gate runs Boundroom's test suite at the tag, so the prepare job runs code no one in the consumer has reviewed. That job can read the consumer's checked-out source and reach the network. **Splitting the run into two jobs protects the consumer's write credentials, not the confidentiality of its source.** For comparison, today's manual sync runs the same code on a person's machine, with that person's credentials within reach. A consumer that can't expose its source to unreviewed release code stays at level 1, which runs no release code.
- **The consumer's own writers are trusted.** Anyone who can change the consumer's default branch or its workflows can change what the job does. Level 3 adds no protection against them, and works only where they can already merge their own changes (see "Level 3 and change management").
- **A person's login is that person.** The approval check can't tell an agent or script using the owner's `gh` login from the owner. Boundroom's control map says the same of its own agent: AGENTS.md forbids it, and nothing technically prevents it.

## What stays true

1. **Off unless the consumer's owner turns it on.** With no update policy, nothing is automatic, which is level 0. Every higher level is set by a reviewed change in the consumer, approved by its owner. A Boundroom release can't set or raise a level. **The enforcing control is the verifier**, which runs only the consumer's already-merged code and carries its own fixed deny list: it refuses any change to the update policy, to either lock name except the two lock fields (invariant 7), to anything under `.github/`, and to the paths the sync's forbidden lists name, whatever the release's manifest or sync script says. RA-UPD-003 also adds the policy to the sync script's forbidden destinations. That second layer catches a mistaken release. It doesn't hold against a malicious one, which ships its own sync script.
2. **Candidate releases only.** The job acts only on a release that meets every condition under "Choosing the target": a `vMAJOR.MINOR.PATCH` tag with no suffix, a published release for it, on Boundroom's `main`, descended from the current pin, attested by `release.yml` for that tag and commit, matching its `.sha256`, not withdrawn, and old enough. It never installs a branch, an untagged commit, or a release up to v0.4.0, which has no attestation.
3. **Full-SHA pins.** The job resolves the tag to its full commit SHA once, then uses that SHA for the sync, the attestation check and the lock. A tag that moves between two runs doesn't change what one run installs.
4. **The sync script is the only path.** Files reach the consumer only as `Tools/boundroom-sync.sh --sync` writes them, with every protection on, and only after the verifier has matched each one to the attested archive. The job never uses `--allow-unverified-source`, never skips or replaces the quality gate, and never writes a manifest-owned file from anywhere but the archive.
5. **Always a pull request.** Every update lands through a pull request against the consumer's default branch, from a new branch whose name is unique to the run. The job never pushes to the default branch, never force-pushes any branch, its own included, and deletes no branch it didn't create.
6. **No bypass.** The job never uses an admin override, a ruleset bypass or a hook skip. It never approves a pull request, its own or another's. When a consumer's rules require a person's approving review, a person approves, at every level. A push from CI runs no Git hook, so the consumer's check runs as a required check on the pull request instead. For Owlory that replaces its pre-push `make repo-automation-check`; it isn't a hook skip.
7. **The lock's other fields stay put.** The job changes the lock's `commit` and `imported_at` only, in the format the file already uses. It never changes `remote`, `repository` or any other field, and never touches the update policy, the queue, handoffs, proofs, the Makefile, hooks or workflows.
8. **Every action names its actor.** The job acts as the consumer's own GitHub App, never as a person and never as `boundroom-agent[bot]`. Its commits, pull requests, comments, issues and merges carry that identity and link the workflow run that made them.
9. **One open sync pull request at a time** per consumer. A newer release supersedes an older open one, as described under "Concurrency".
10. **Report, never force.** On any failure the job stops, says why in a fixed reason code, and changes nothing it can't undo by closing a pull request.
11. **Kill switches.** The consumer's owner can stop the job at once without a code change (see "Kill switches"). Lowering the level, or deleting the policy, takes effect on the next run.
12. **The job can't approve its own change.** A sync pull request that changes the update job's code or anything it depends on, the sync scripts, the manifest or the policy schema is never merged at level 3. A person approves it (the `updater_changed` and `manifest_changed` conditions).
13. **Release code never holds a write credential.** The publish job runs only the consumer's default-branch copy of the update job and, read-only, the consumer's own vendored `Tools/boundroom-sync.sh --status`. It never runs `--check` or `--sync` with `--pin`, because both run the release's quality gate. It never reads a value prepare computed into a script, and treats prepare's files as untrusted data.
14. **Boundroom's own controls don't change.** A person still creates every release tag. Nothing in this spec merges into Boundroom's `main`, creates a tag or edits a release.

## The levels

All levels are off by default. A higher level does everything the levels below it do.

| Level | Name | What runs | What it changes |
| --- | --- | --- | --- |
| 0 | off (default) | Nothing on a schedule. `--status --desired latest` reports staleness when someone runs it. | Nothing |
| 1 | notify | The job's own code and the consumer's vendored sync script, read-only. No release code. | One issue in the consumer, opened, updated or closed. No file changes. |
| 2 | propose | Prepare runs the target release's sync, gate included, without write credentials. Publish verifies the result and opens a sync pull request. | A branch and a pull request. It never merges. |
| 3 | auto-install | At level 2, and the job also merges a sync pull request that meets every condition, after the consumer's required checks pass, without a per-pull-request approval. | A merge to the default branch, under a standing approval |

### Choosing the target

Every run starts from a fresh clone, made by the job's own code before any release code runs:

```bash
git clone "<policy source.remote>" boundroom   # full history, so origin/main and every tag on it are there
git -C boundroom fetch --tags origin
```

The clone's `origin` is then exactly the policy's `source.remote`, which must equal the lock's `remote`, so the sync's `--expect-remote` check compares equal strings. (`actions/checkout` would name `origin` without the `.git` suffix and fetch neither history nor tags, so the job doesn't use it for Boundroom.)

A tag is a **candidate release** when all of these hold. The job checks them itself and fails closed: a check it can't make counts as failed.

1. Its name matches `vMAJOR.MINOR.PATCH` with no suffix, and it is later than v0.4.0.
2. The releases API lists a published release for it that is neither a draft nor marked pre-release, and that tag resolves to the same commit in the API as in the clone. A tag whose `release.yml` run failed has no release, so it is never a candidate.
3. Its commit is on the clone's `refs/remotes/origin/main` (`git merge-base --is-ancestor <sha> refs/remotes/origin/main`). With no `origin/main`, nothing is a candidate (`release_unverified`).
4. Its commit descends from the current pin (`git merge-base --is-ancestor <pin> <sha>`). A new tag on an older commit of `main` would be a "patch" by number and a downgrade in fact, so it is never a candidate (`not_descendant`).
5. It isn't withdrawn (open decision 7).
6. Its archive verifies against its `.sha256` and against its attestation, bound to the tag and the commit:

   ```bash
   gh attestation verify "boundroom-<tag>.tar.gz" \
     --repo raelldottin/boundroom \
     --signer-workflow raelldottin/boundroom/.github/workflows/release.yml \
     --source-ref "refs/tags/<tag>" --source-digest "<sha>" \
     --deny-self-hosted-runners
   ```

   Without `--source-ref` and `--source-digest`, a copy of `release.yml` run from any branch would sign under the same workflow path. The repository, signer workflow and ref pattern are constants in the job's code, with a test, not values the policy can change.
7. It is at least `min_age_hours` old (default 24, floor 24), counted from the release's publish time in the API. No release code runs in the consumer before then.

Which candidate a run acts on depends on the level:

- **Level 1** reports the newest candidate, ignoring conditions 6 and 7, and lists every release in between.
- **Level 2** proposes the newest candidate.
- **Level 3** takes the newest candidate whose whole range from the pin passes the level 3 conditions. When a newer candidate exists that doesn't, the pull request body and the issue name it, and the next run proposes it at level 2 once this one has merged.

So a consumer pinned at v0.7.0 under a patch-only policy installs v0.7.2 once its cool-off passes (2026-12-07 23:18Z), even though v0.8.0, a minor, appeared that morning. The first version of this spec always took the latest release, so it would have answered `bump_not_allowed` and installed nothing in the only patch cluster so far.

### Level 1: notify

The job runs the consumer's own vendored script, `Tools/boundroom-sync.sh --status --json --desired <tag> --source <clone>` (RA-UPD-002), for the target it chose, and reads nothing else from the clone except data: tags, `CHANGELOG.md` at each tag's commit, and the archive's manifest. `--status` reads the source's manifest and Git objects and runs nothing from it. A vendored copy older than RA-UPD-002 can't answer, and the job reports `updater_too_old`.

When the consumer is behind, the job opens one issue titled "Boundroom vX.Y.Z is available (this repository pins vA.B.C)", or updates the issue already open. The issue lists every release in between and links each one's notes. It marks the releases whose `CHANGELOG.md` section at the tag's commit has a "Consumer action" or "Removed" heading. It reads the changelog file, not the GitHub release body, which anyone with write access to Boundroom can edit. It also notes when the workflow template (`automation/examples/boundroom-update.yml`) changed in the range, because a template entry is never overwritten, so a fix to it reaches a consumer only when a person copies it. It prints the update and rollback commands from `--status`. When the consumer is current, the job closes the issue. Any other attention code from `--status`, such as an unreadable lock or drift, goes into the issue as a separate finding, because it needs a person whatever the release.

A check run on the default branch would be an alternative to an issue. The issue is proposed because it needs no `checks: write` permission and doesn't make a red mark on unrelated commits.

### Level 2: propose

When a candidate is newer than the pin, the job:

1. chooses the target and takes its full SHA, as above;
2. in the prepare job, runs the release's own `Tools/boundroom-sync.sh --sync` once, from the clone detached at that SHA, with `--target <consumer>`, `--pin <sha>`, `--expect-remote <source.remote>` and the policy's `omit` list. That is one run of the quality gate (see "Cost");
3. in the publish job, builds the change itself from the base tree and the attested archive, verifies it, and sets the lock's `commit` to that SHA and `imported_at` to the import time, and nothing else;
4. commits on the branch `boundroom-update/<tag>-<run id>`, and opens a pull request titled "Sync Boundroom <tag> (from <old tag or commit>)".

The consumer's check, named in the policy, runs as a required check on the pull request. When it isn't a required check, prepare also runs it before anything is published, and level 3 is unavailable (see the conditions).

Prepare runs the release's own sync script, not the consumer's vendored copy, because the archive is what that release's script writes, and an older script may refuse or misread a newer manifest. Using the vendored copy wouldn't make prepare safer: the release's quality gate runs in the same job, so nothing in prepare is a trust boundary. The verifier is.

The pull request body records the tag, its full SHA, the previous pin, the release range with each release's notes linked, the attestation and checksum results, the prepare job's result, the workflow run URL and the actor. Every value in it comes from the publish job's own checks. It carries the label `boundroom-update`. Merging it is the consumer owner's decision, as it is today.

### Level 3: auto-install

At level 3, the job also merges a sync pull request that it opened when every condition below holds. It checks them again immediately before the merge. It re-runs the verifier on the pull request's head tree against its base and the attested archive, and merges that exact head with `gh pr merge <number> --match-head-commit <head sha>`, using a merge method the consumer allows. Commit authorship isn't evidence, since any writer can set it; the tree is. If any condition fails, the pull request stays open as a level 2 pull request, labelled with the reason, for a person to decide.

The conditions are one pure function, `update_policy.auto_install_decision(policy, range, pull_request, repository, now)`, which returns `merge` or a list of reason codes. Its tests are output-based, and each condition has a test that fails when the condition is removed.

| Condition | Default | Reason code when it fails |
| --- | --- | --- |
| The standing approval verifies from the default branch's history and hasn't expired (see "Verifying the standing approval") | Required | `approval_unverified`, `approval_expired` |
| The current pin is itself a release's commit. A hand-picked commit means a person is managing the pin. | Required | `pin_not_a_release` |
| Every release from the pin to the target is a bump the policy allows: patch only, unless the policy adds minor. A major release, or any prerelease, is never auto-installed. | patch | `bump_not_allowed` |
| No release in the range has a "Consumer action" section in `CHANGELOG.md` at its tag's commit. That marks a release whose upgrade guide says "What to do". | Required | `consumer_action_required` |
| No release in the range has a "Removed" section there | Required | `removal_in_range` |
| No release in the range is older than the "Consumer action" convention (RA-UPD-004), since an older release can't say whether it needs action | Required | `release_unclassified` |
| The cool-off has passed since the target release was published | 72 hours | `cool_off` |
| No release in the range was withdrawn (open decision 7) | Required | `release_withdrawn` |
| The manifest is unchanged between the pin and the target: no new or removed destination, no `delete_stale`, `template` or `preserve_executable` flip, no change to optional components or runtime dependencies | Required | `manifest_changed` |
| The change doesn't touch the update job or what it depends on: `automation/update/`, both vendored sync scripts, the manifest and `automation/schemas/boundroom-update.schema.json` (invariant 12) | Required | `updater_changed` |
| The verifier passes on the pull request's head tree at merge time | Required | `head_unverified` |
| The consumer's Boundroom check, named in the policy, is a required status check pinned to the GitHub Actions integration; every required check passed at the head; and GitHub reports the pull request mergeable without a bypass | Required | `boundroom_check_not_required`, `checks_not_green`, `not_mergeable` |
| The default branch's rules require a pull request, and the job can read every rule that applies | Required | `no_pull_request_rule`, `rules_unreadable` |
| The rules don't require an approving review, and set no pull request parameter the job doesn't know. If they do, a person approves, and level 3 acts as level 2 there. | Required | `review_required` |
| The App's token can't bypass any ruleset on the default branch: every applicable ruleset reports `current_user_can_bypass: never` | Required | `app_can_bypass` |
| No open `boundroom-update:failed` issue exists that the job's App or a person with write access opened (see "Failure handling") | Required | `suspended` |
| No kill switch is set | Required | `kill_switch` |

The required-check condition is pinned to an integration because a pull request's own CI could otherwise post a green commit status under the required name. The GitHub Actions integration's id is 15368, which is what Gymphant's required check names.

`updater_changed` covers the update job's whole import graph, not just its own folder: a test in RA-UPD-005 fails if any module under `automation/update/` imports anything outside that folder and Python's standard library.

A newer candidate during the cool-off becomes the target only if the whole range still passes, with its own cool-off. When releases come often, as in early December, level 3 may wait for a quiet spell. The level 2 pull request is open the whole time, so a person can merge it sooner.

A security patch that restricts a behavior has a "Consumer action" section, so it waits for a person. Whether a security fix should be auto-installed anyway is open decision 4.

### Verifying the standing approval

The policy names `approved_by`, but a name written in the file it authorizes proves nothing: in a consumer that requires no review, which is the only kind where level 3 can merge, any writer could put their own login there and merge. So the job derives the approval from the default branch's history and the GitHub API, and reads no date from the file except as a limit:

1. Find the most recent commit on the default branch that touched `automation/boundroom-update.json`.
2. That commit must belong to a merged pull request into the default branch: its merge or squash commit, or, for a rebase merge, one of the commits that merge wrote. A direct push fails this check.
3. That pull request's author and the person who merged it must both be `approved_by`, a user account, never the job's App or another bot.
4. `approved_by` must hold the admin role on the consumer now, read through the collaborator permission API at every merge, so losing the role revokes the approval.
5. The approval starts at that pull request's merge time. It expires at the earlier of the policy's `expires_on` and the merge time plus 180 days (open decision 3).

Because step 1 takes the latest commit that touched the file, any later change to it, by a direct push or by anyone else's pull request, leaves the approval unverified until `approved_by` merges the file again. If the job's token can't read any of this, the approval is unverified. A policy the job can't verify acts as level 2.

### Level 3 and change management

Boundroom's change-management rule is that a person approves every change to what is released or deployed, per pull request, and that the author never approves. Level 3 departs from that on purpose, so this spec takes it on directly:

- **Level 3 is a standing approval, not no approval.** The consumer's owner approves a class of change once: a sync pull request from a candidate Boundroom release that meets every condition above. The approval is the pull request that sets `level` to `auto-install`, authored and merged by that owner. It records who approved, when, which bumps, and when it expires. ITIL calls a pre-authorized, low-risk, repeatable change a standard change. SOC 2 doesn't define one: CC8.1 asks that changes be authorized, and whether a standing authorization meets that for a given audit is the auditor's call, not this spec's.
- **It only works where the rules allow it, and those are rules that don't require review.** If a consumer's branch rules require an approving review, the job can't merge without bypassing them, and it never bypasses (invariant 6). Level 3 is then impossible by construction, and the job reports `review_required`. Where level 3 can work, any writer can already merge their own pull request. Level 3 doesn't add a review that isn't there. What it adds is a record of who authorized the class of change, and a job that holds every merge to the conditions.
- **It is recorded and revocable.** The policy file's history and its pull request are the record. The owner revokes it by lowering the level in a pull request, or at once with a kill switch. It expires on its own, after at most 180 days by default, so it gets reviewed again.
- **Repositories under per-merge approval controls must not enable it** unless their own control map lists the standing approval and its conditions. Boundroom is not a consumer of itself, so level 3 never applies to Boundroom's `main`. Its ruleset requires a code owner's approval with no bypass, and that stays.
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
  "omit": ["benchmark"],
  "runtime": {
    "python": "3.12",
    "setup": "python -m pip install 'pydantic>=2,<3'"
  },
  "consumer_check": {
    "command": "make repo-automation-check REPO_AUTOMATION_SOURCE=\"$BOUNDROOM_SOURCE\"",
    "required_check": "Boundroom check"
  },
  "min_age_hours": 24,
  "auto_install": {
    "allow": ["patch"],
    "cool_off_hours": 72,
    "approved_by": "consumer-owner-login",
    "expires_on": "2027-06-05"
  }
}
```

- `level` is `off`, `notify`, `propose` or `auto-install`. A missing file means `off`.
- `source` must match the lock's `remote` and `repository`, and the job's own constants. A mismatch stops the job with `source_mismatch`, because the lock's remote is the consumer owner's to change (SPEC-005), and the policy can't point the job at another repository.
- The base branch is the repository's default branch, read from the API. There is no field for it, so a policy can't aim the job at another branch.
- `omit` is passed to the sync as `--omit`. A consumer whose Makefile also passes `--omit` keeps two lists that can drift. When they do, the consumer's check reports drift on the pull request, which fails it. RA-UPD-008 has each consumer's Makefile read the list from the policy instead.
- `runtime` is what prepare installs before the sync, so the sync's runtime check (protection 9) asks an interpreter like the one the consumer's harness uses. `setup` is the consumer's command for its harness dependencies.
- `consumer_check.command` is the consumer's own check. The job sets `BOUNDROOM_SOURCE` to the clone's path for it. `required_check` is the name of the required status check that runs it on pull requests.
- `min_age_hours` is how long after a release is published before any of its code runs in the consumer, at least 24.
- `auto_install` is required when `level` is `auto-install`, and ignored at lower levels, so stepping down is a one-word change. `allow` holds `patch`, or `patch` and `minor`. `cool_off_hours` is at least 24. `expires_on` can shorten the approval, never lengthen it past 180 days from the merge. `approved_by` names the person whose approval the job verifies, as "Verifying the standing approval" describes. There is no `approved_on`: the date is the merge time.
- The schedule isn't in the file. It lives in the consumer's workflow, which the consumer's owner reviews like any other workflow change.

## Where it runs, and with what credentials

### In the consumer's own CI

Boundroom ships a workflow template, `automation/examples/boundroom-update.yml`, as a template entry. The sync copies it once and never overwrites it. The sync can't write `.github/`, so the template never becomes a workflow by itself. The consumer's owner copies it into `.github/workflows/` and picks the schedule, in a reviewed pull request. That pull request is the schedule's approval. The workflow pins every action to a full commit SHA, as Boundroom's own do.

The job's code ships as manifest-owned files under `automation/update/`, so a consumer runs the copy its lock pins, and a new release's copy runs only after its sync pull request merges. Changes to it are never auto-installed (`updater_changed`). The job reads Boundroom over anonymous HTTPS: the repository is public. It uses no Boundroom-held credential, and Boundroom holds none for any consumer.

### Identity

- **Level 1** uses the workflow's `GITHUB_TOKEN` with `issues: write` and `contents: read`.
- **Levels 2 and 3** need a GitHub App that the consumer's owner creates and installs only on that consumer, for example `<consumer>-boundroom-update`. The App is required because GitHub doesn't start workflow runs for events made with `GITHUB_TOKEN`, other than `workflow_dispatch` and `repository_dispatch`, so a sync pull request opened with it would never run the consumer's required checks.
  - Its permissions are `contents: write`, `pull_requests: write`, `issues: write`, read access to checks and statuses, and metadata. It has no `workflows` permission, so GitHub itself refuses any push from it that changes `.github/workflows/`. It has no administration, secrets or environments permission. Whether it gets `actions: write`, only to rerun a failed check, is open decision 12.
  - Its private key is a secret of an Actions environment, for example `boundroom-update`, whose deployment branch policy allows only the default branch. A workflow run from any other branch, including a `workflow_dispatch` of a branch's edited copy of the workflow, can't read it. A consumer whose plan doesn't offer environment secrets for its repository can't use levels 2 and 3.
  - Each publish run mints its token with `actions/create-github-app-token`, scoped to the permissions that run needs, and the token expires within the hour.
- Never a person's token. Never `boundroom-agent[bot]`, which is the agent's identity, is installed only on Boundroom, and should stay distinguishable from a scheduled job in the audit record.

### Two jobs

The update installs code from a newer release, and that code runs during the update: the sync script at the tag, and its quality gate, which runs Boundroom's test suite. So the workflow splits the run in two, as `release.yml` keeps its signing job apart from repository code. What the split protects is the write credential (see "What the design trusts").

1. **Prepare**, with `permissions: contents: read`, no secrets and no environment.
   - It checks out the consumer at the default branch with `persist-credentials: false`, so no token is left in `.git/config`.
   - It runs the job's own code first. That code clones Boundroom, chooses the target and checks every candidate condition, so a release that is too new, withdrawn, off `main`, a downgrade or unattested runs nothing. Only then does it detach the clone at the target's SHA, install the policy's `runtime`, and run `--sync` once, as level 2 describes.
   - It restores and saves no cache. Its output is the list of paths the sync changed, with their resulting modes, and a JSON summary for display, uploaded as run artifacts.
   - Not restoring a cache isn't enough on its own: code running in a job can obtain the runner's runtime token and write cache entries directly. A cache written by a run on the default branch is readable from every branch. So no job in the consumer that holds a write credential may restore a cache that a scheduled run on the default branch could have written. That holds for publish, and for the consumer's other privileged workflows. Open decision 13 asks whether prepare should go further and run the release's code in a container that gets none of the runner's tokens.
2. **Publish**, with the App token from the environment.
   - It runs only on `schedule` or `workflow_dispatch`, and checks for itself that `github.ref` is the default branch.
   - It runs only the consumer's default-branch copy of `automation/update/`, and the consumer's vendored `--status` for read-only facts. It restores no cache and checks out with `persist-credentials: false`, pushing with the minted token explicitly.
   - It uses none of prepare's job outputs. It downloads prepare's artifacts as untrusted data and parses them with its own code. It never interpolates any of their values into a `run:` script, and never executes them. It recomputes everything it acts on: the clone, the target and every candidate condition, the attestation and checksum, the release range, each release's changelog classification and the cool-off.
   - It then builds the commit's tree itself: the base tree, plus, for each path prepare listed, that path's bytes from the attested archive or its deletion. So no byte prepare wrote reaches the commit. Prepare's list only says which paths change.
   - The verifier then checks that tree against the base, path by path:
     - Every changed path other than the lock is a destination in the archive's manifest, and none is on the verifier's fixed deny list. The deny list is both lock names (whose only allowed change is the lock rule below), `automation/boundroom-update.json`, everything under `.github/` and `.githooks/`, `Makefile`, `automation/runner-rules.md`, and everything under `automation/queue/`, `automation/handoffs/`, `automation/proofs/` and `automation/smoke/`. It also refuses everything outside the places the sync may write (`automation/`, `docs/workflows/`, `THIRD-PARTY-NOTICES.md` and the two sync scripts). Paths are compared casefolded, as the sync compares them.
     - Every added or changed file is a regular file, byte for byte the archive's, with the mode the archive gives it: `100644`, or `100755` where the manifest sets `preserve_executable`. A symlink (`120000`), a gitlink (`160000`) or any other mode is refused, in the archive and in prepare's list alike.
     - An existing file under a template entry is never changed. A template file the consumer doesn't have yet may be added, from the archive.
     - Every deletion is either under a directory the manifest marks `delete_stale` and absent from the archive, or a file of a component the policy omits (what the sync's `omitted_files` removes). Nothing under a template entry is ever deleted.
     - The lock's change is exactly its `commit` and `imported_at`, written by publish itself.
     - No other path changed.
   - Only then does publish commit, push the branch and open the pull request, or merge at level 3.

The archive is byte for byte what `--sync` at that commit writes into an empty target ([Releases](../workflows/boundroom.md#releases)). That is why publish can check prepare's work without trusting it. A path prepare wrongly left out can only make the pull request incomplete, and the consumer's required check reports that as drift.

Because the consumer's merged copy of the verifier decides, a release can't relax it, and a change to the verifier itself arrives only through a sync pull request a person merges (`updater_changed`).

### The quality gate on CI

The sync's protection 8 runs `make reusable-check` in the Boundroom checkout at the tag before any file is read. On CI that needs `uv` and Boundroom's development dependencies. The job pays that only when a candidate is newer than the pin: the target is chosen first, and a current consumer stops there.

The gate always runs in full, and never with a waiver. A failure in the consumer's CI after the same commit passed in `release.yml` is either a real difference in environment or a flaky test. So prepare runs the sync once more in the same job before reporting `gate_failed`, and later runs don't rerun the gate for that SHA while the `gate_failed` issue for it is open (`gate_failed_known`). A newer candidate gets its own run.

Accepting the release workflow's attested gate run in place of a rerun would need a new sync flag, its own design, and review as a change to a control. It's open decision 5, and nothing here depends on it.

### Concurrency

- The workflow sets a `concurrency` group with `cancel-in-progress: false`, so two runs never overlap.
- **One open sync pull request.** The job finds its open pull requests by label and by its App as the author. If one is open for the target, it does nothing new.
- **Superseding.** If one is open for an older release and its head tree still verifies, the job closes it first, with a comment naming the new target, then opens the new one on a new branch. If opening fails, the next run opens it, so there is never more than one open. If a person has pushed to the old one, the job leaves it open, opens nothing, and reports `manual_changes_on_update_branch`.
- **A person's sync.** If any other open pull request changes the lock, the job assumes a person is syncing by hand, opens nothing, and reports `manual_sync_open`.
- **Conflicts.** If the default branch has changed Boundroom-owned files or the lock since the pull request was opened, the job closes it with a comment and, on the next run, opens a new one from the new base, on a new branch. It never force-pushes, and it reuses no branch name.

### Failure handling

| What fails | What the job does |
| --- | --- |
| Choosing the target: no `origin/main`, tag not on it, no published release, not descended from the pin, withdrawn, no valid attestation, checksum mismatch | No pull request. Issue with `release_unverified`, `not_descendant` or `release_withdrawn`. Too new isn't a failure: the job waits. |
| A sync refusal: dirty source, wrong origin, runtime dependency missing, a forbidden destination | No pull request. Issue quoting the refusal, `sync_refused`. |
| The quality gate at the tag, twice in one run | No pull request. Issue with the tail of the output and the SHA, `gate_failed`. Later runs skip that SHA while the issue is open. |
| The consumer's own check, when prepare runs it | No pull request. Issue, `consumer_check_failed`. |
| The verifier | No pull request. Issue, `patch_unverified`. This means prepare proposed something the release doesn't hold, or the verifier and the release disagree, and both need a person. |
| The consumer's required checks on the pull request | The pull request stays open, labelled `boundroom-update:checks-failed`, with a comment naming the failing checks. Level 3 doesn't merge it. A rerun, by a person or under open decision 12, that passes clears the label on the next run. |
| A conflict, because the default branch changed Boundroom-owned files or the lock | Close the pull request with a comment, and open a new one from the new base on the next run, on a new branch. |
| After a level 3 merge, the default branch's checks fail at the merge commit | After one rerun (open decision 12), or at once without it: open a `boundroom-update:failed` issue, which suspends level 3 until a person closes it, and open a rollback pull request that syncs back to the previous pin by the same path. The rollback is never auto-merged. |

Issues are found by label, and count only when the job's App or a person with write access opened them. An issue anyone else opened is reported, never obeyed. An issue form can apply a label for an outsider in a public repository, and obeying such an issue would only stop work, which is the safe direction, but it would let an outsider stall updates.

Each run uploads its JSON summary, with the level, the decision, the reason codes and the release range, as an artifact. It also writes the summary to the run's step summary. Those are run evidence, not a store. The only state a gate reads is the open issues above, and each of them can only stop work.

### Kill switches

- **At once:** the consumer's Actions variable `BOUNDROOM_UPDATE=off`. The job reads it first and exits without writing anything. Disabling the workflow in GitHub also works, and lands in the audit log.
- **Level 3 only:** an open `boundroom-update:failed` issue suspends merging. A person with write access can open one by hand.
- **By review:** lower `level` in the policy, or delete the file.
- **From Boundroom:** nothing can reach into a consumer, by design. A person can withdraw a release (open decision 7), and a withdrawn release is never proposed or installed.

## Plugin updates

The plugin is skills only. It can't change a person's Claude Code settings, and this spec doesn't add a hook, MCP server or background process to it. That would need a separate design decision (SPEC-002). Nothing installs a plugin update without the person's own setting.

What Claude Code supports today, from its documentation, checked 2026-12-07:

- **A tag `ref` stays on that tag.** "A marketplace added with a branch or tag `ref` updates to the latest commit of that ref." A Boundroom tag never moves, so a marketplace pinned to `v0.8.0` stays at v0.8.0 forever. Nothing follows the newest semver tag.
- **Auto-update is per marketplace and off for third-party marketplaces.** Setting `autoUpdate: true` on `extraKnownMarketplaces.boundroom` in a settings file turns it on. In an interactive session, Claude Code waits a random delay of up to ten minutes after the first message, then refreshes every marketplace with auto-update on. `DISABLE_UPDATES=1`, `DISABLE_AUTOUPDATER=1` and `CLAUDE_CODE_DISABLE_NONESSENTIAL_TRAFFIC=1` each turn the whole pass off, unless `FORCE_AUTOUPDATE_PLUGINS=1` is also set. On a tag ref it does nothing useful, because the tag doesn't move.
- **No command changes a marketplace's ref.** The person edits the ref in the settings file that declares the marketplace, and Claude Code re-fetches a declared marketplace whose source changed. The documentation says `marketplace add` writes the marketplace to `extraKnownMarketplaces` in user settings, but doesn't spell out the key that holds the ref; on the owner's machine it is `extraKnownMarketplaces.boundroom.source.ref`. `claude plugin marketplace remove` uninstalls the marketplace's plugins; the review read the command reference as doing so only when the marketplace is removed from the last settings scope that declares it. Running `marketplace add` again was reported to say the marketplace is already on disk and exit 0, which suggests it doesn't replace the ref. Neither is an update path.
- **Update detection uses `version`.** `claude plugin update` replaces the cached copy only when the computed version changes. Boundroom's manifests carry the release number, so a new tag means a new version.

So this spec proposes two things:

1. **A read-only warning in `boundroom-status` (RA-UPD-010).** The skill compares the plugin's own manifest version with the release the synced copy is pinned to. The synced copy doesn't record a release number: `plugins/boundroom/plugin.json` isn't a manifest entry, so the supervisor's `telemetry.VERSION_FILE` is absent in a consumer and its version falls back to the lock's pin, and the lock holds only a SHA. So mapping the pin to a release needs Boundroom's tags, from a local Boundroom checkout the person names or from `git ls-remote --tags <lock remote>`, a read-only network call. The skill makes that call only when the person asks (open decision 11). When the plugin is older, it says so and prints the exact edit: set the ref to the new tag in the file that declares the marketplace, then run `claude plugin marketplace update boundroom` and `claude plugin update boundroom@boundroom`.
2. **Document the person's own opt-in (RA-UPD-010),** in the upgrading guide's step 5: pin a tag and update by hand, which is the default. Following new releases automatically would need a ref that moves to each release, together with `autoUpdate: true`. Boundroom has no such ref. Installing from `main` would follow untagged commits, which SPEC-002 rules out. Open decision 8 covers the options. Until the owner decides, the person's opt-in is the hand edit above.

Codex and Hermes are out of scope here. Hermes requires a full commit SHA as `--ref`, so it has nothing to follow.

## Proposed AGENTS.md changes

This pull request doesn't edit AGENTS.md. These texts are proposed, and each lands in the slice named, with the owner's approval. Changes 5 to 7 amend the three rules that would otherwise contradict changes 1, 2 and 4.

1. **Consumer Repositories, replacing "Automatic consumer updates, including Owlory, are not implemented. Every sync starts from a person's request."** (RA-UPD-008):

   > Automatic consumer updates follow SPEC-018 (`docs/architecture/consumer-auto-update.md`). A consumer gets them only at the level its owner set in its `automation/boundroom-update.json`, through a reviewed change in that consumer. With no such file, every sync starts from a person's request. The update job is the consumer's own scheduled workflow, under the consumer's own GitHub App: it is not the agent, and the agent never acts as it or holds its key. The job reaches the consumer only through the sync script and a pull request, and sets only the lock's `commit` and `imported_at`.

2. **Merging a sync pull request, a new last paragraph** (RA-UPD-009):

   > A consumer at SPEC-018 level 3 has given a standing approval, recorded in its update policy, for its update job to merge sync pull requests that meet that spec's conditions. Only the job merges under it. The agent never merges a sync pull request on the strength of a standing approval, and it never sets or raises a consumer's level.

3. **Agent Authority and Human Approval, under "A person must approve":** (RA-UPD-008):

   > - **a consumer's update level, its schedule, its Actions spending, and a standing approval to auto-install (SPEC-018).** The consumer's owner approves each as a reviewed change in that consumer. Level 3 is a separate approval from levels 1 and 2.

4. **Consumer Repositories, what the agent may do** (RA-UPD-008, open decision 6). Either add:

   > An agent MAY open a pull request in a consumer that adds the SPEC-018 update workflow and an update policy at level `off`, `notify` or `propose`, after the consumer's owner asks for it. It MUST NOT propose level `auto-install`; the consumer's owner writes that change.

   or leave the rule as it is, so that the consumer's owner adds the workflow and the policy. If the rule stays, change 7 isn't needed.

5. **Agent Authority and Human Approval, amending "merging a consumer sync pull request (see Consumer Repositories)"** (RA-UPD-009), to:

   > - **merging a consumer sync pull request** (see Consumer Repositories), except one that a consumer's SPEC-018 update job merges under that consumer owner's standing approval. The agent never merges one under it.

6. **Consumer Repositories, amending "Consumers receive changes only through `Tools/boundroom-sync.sh`…"** (RA-UPD-008), by adding after it:

   > A consumer's SPEC-018 update workflow and update policy are the consumer's own files, not Boundroom content. Its owner adds them, or the agent does under the rule below, through a reviewed pull request. They never arrive through a sync.

7. **Consumer Repositories, amending "commit anything to a consumer branch beyond the sync result and that lock pin"** (RA-UPD-008, only with change 4), to:

   > - commit anything to a consumer's sync branch beyond the sync result and that lock pin, or anything to a SPEC-018 setup branch beyond the update workflow and an update policy at level `off`, `notify` or `propose`, or use `--allow-unverified-source`.

## Proposed control map changes

This pull request doesn't add these rows to the control map. RA-UPD-008 adds a section "Consumer updates (SPEC-018): SOC 2 CC8.1" with them:

| Control | Status | Evidence |
| --- | --- | --- |
| A release can't change a consumer's update policy, locks, workflows or forbidden paths | Enforced by the verifier's fixed deny list, in the consumer's merged copy of the update job, whatever the release's manifest or sync script says. The sync script's forbidden list (protection 5) is a second layer against a mistaken release only. | `test_update_verifier.py`, including a release whose own manifest and sync script both target the policy; `test_boundroom_sync.py` |
| A consumer updates automatically only at the level its owner set by a reviewed change | Enforced by the update job, which reads the policy from the default branch only | The policy's history and its pull requests |
| A level 3 merge happens only under a verified, unexpired standing approval and every condition | Enforced by the update job: the approval is derived from the latest commit that touched the policy, its merged pull request, its author and merger, and the approver's admin role, dated from the merge; each condition has a test | `test_update_policy.py`, each run's JSON summary |
| The update job installs only candidate releases, verified against the attested archive | Enforced by the publish job: the releases API, `origin/main` and ancestry checks, and `gh attestation verify` bound to the tag, commit, signer workflow and hosted runners, then the tree verifier | Each run's summary |
| Release code never holds a consumer's write credential | Enforced by the workflow: prepare has `contents: read`, no secrets and `persist-credentials: false`; the App key is an environment secret limited to the default branch; publish runs no release code and uses no prepare output | Workflow file, environment settings |
| Boundroom's `main` gets no standing approval, and a person creates every tag | Enforced: `main` ruleset, release-tag ruleset (unchanged) | Ruleset configuration |

And these lines under "What this page can and can't claim": the update job doesn't protect the consumer's source from a release's code, and nothing it checks proves a genuine release is benign. A consumer that enables level 3 records the standing approval in its own control map, and nothing here attests that an auditor accepts it.

Separately, this revision adds one row and one owner action to the control map now, because they are true of Boundroom today whatever happens to this spec: releases aren't immutable, so their assets can be replaced (S1 in "Revisions").

## Measuring it

What you don't measure regresses. Every metric below comes from GitHub data that already exists, computed by a read-only script, `Tools/update_metrics.py` (RA-UPD-011). It reads release publish times, the lock's history in each consumer, and the job's labelled pull requests and issues. It writes a report and stores nothing.

- **Time to adopt.** For each release and consumer, the time from the release being published to a merge on the consumer's default branch whose lock pins that release's commit. It's reported as a median and a 90th percentile per level. The baseline is computed from today's lock histories before any level ships, so the change is measured against the manual process.
- **Days behind.** For each consumer, the days in a period when its pin was behind the newest release.
- **Failed-update rate.** Sync pull requests whose required checks failed after any rerun, over sync pull requests opened. It's reported per release, so a bad release shows up across consumers. Failures that passed on a rerun are counted apart, as the flake rate.
- **Refusal mix.** The count of each reason code. A spike in `gate_failed` or `patch_unverified` is a defect to chase, not noise.
- **Merged unchanged.** Level 2 pull requests that a person merged with no commit added, over level 2 pull requests merged. This is the evidence that a level 2 pull request is what a person would have merged anyway, and it's the bar for trying level 3.
- **Auto-install regret.** Level 3 merges followed within 7 days by a `boundroom-update:failed` issue, a rollback or a fix by a person, after the rerun that open decision 12 allows. This is the number that says whether the conditions are safe.

A small sample proves less than it seems. Zero regrets in 20 installs still allows a true regret rate of up to about 14% at 95% confidence (the exact one-sided bound, `1 - 0.05^(1/20)`). At the release rate so far, four patch releases between v0.5.0 and v0.8.0, 20 installs across two consumers could take months. So the bar for level 3 is set on level 2 evidence, and the owner sets it knowing that bound (RA-UPD-012).

### Testing the tests

- `auto_install_decision`, the target chooser, the approval verifier, the tree verifier and the lock writer are pure functions with output-based tests, and they're run under the mutation harness ([mutation testing](../reference/mutation-testing.md)). Every surviving mutant is either killed by a new test or recorded with a reason.
- **A seeded-bad-release canary (RA-UPD-007)** in disposable repositories: a Boundroom fork that publishes bad releases, and a consumer fixture that runs the job against each one. The bad releases are a tag off `main`, a tag with no published release, a tag on an older commit of `main`, a release with no attestation, a release attested from a branch's copy of `release.yml`, a tampered archive, a gate-failing tag, a release with a "Removed" section in its changelog but not its release notes, a minor at a patch-only policy, a release inside its minimum age and one inside its cool-off, a release that changes the updater, one that changes the manifest, one whose own manifest and sync script target the update policy, and one whose archive holds a symlink. It also forges a standing approval: a policy edited by a pushed commit, and one merged by a non-admin writer. The canary passes only if each one is refused with the expected reason code, and a good release goes through.
- The fork signs under its own repository identity, so the canary can't pass with the production constants. The production repository, signer workflow and ref pattern stay constants with their own test. The canary's consumer fixture substitutes its fork's values through a test-only seam that the production workflow can't reach, and a test fails if the production code path reads them from anywhere else.

## Cost

None of this runs on the supervisor's paths. RA-UPD-002 adds `--json` to the sync script's `--status`, which reads what `--status` already reads. The update job's cost is the consumer's CI time, which grows with Boundroom's test suite and not with the consumer's queue.

- **Current consumer:** one clone of Boundroom and the job's own checks, on every scheduled run.
- **Behind, at level 2 and up:** each `make reusable-check` run took about two and a half to three minutes on Linux, and about six minutes on macOS, in `release.yml`'s runs for v0.7.2 and v0.8.0, with a warm `uv` cache. Without a cache, which prepare can't use, it takes longer. With `--pin`, `--check` runs the full gate as well as `--sync` does, so the first version of this spec, which ran `--check` and then `--sync`, ran it twice. Prepare now runs `--sync` once.
- **The pull request's required checks** run the consumer's Boundroom check again. Owlory's `make repo-automation-check` is `--check --pin`, so that's a second gate run per update, and it needs a Boundroom clone on that runner too. A consumer whose required checks run on macOS, as Gymphant's do, pays its usual macOS minutes per pull request on top.
- **A failing release** costs two gate runs in one run, then nothing for that SHA while its issue is open.

Owlory and Gymphant aren't public repositories, so these are billed Actions minutes, and macOS minutes cost several times Linux minutes. Enabling the job in a consumer is a spending decision for its owner (proposed AGENTS.md change 3), separate from the schedule.

## Delivery slices

| Slice | What | Needs |
| --- | --- | --- |
| RA-UPD-001 | This spec | — |
| RA-UPD-002 | `--status --json`: one versioned object with `behind`, the desired release and its SHA, the release range, and the attention codes, so a job can tell behind from broken. It builds on #384. Tests for each code. | #384 (merged) |
| RA-UPD-003 | The update policy schema and validator; `automation/boundroom-update.json` added to the sync's forbidden destinations, with a test | 001 |
| RA-UPD-004 | The "Consumer action" section in `CHANGELOG.md`, which `Tools/changelog_section.py` reads, and a test that the section is there exactly when the upgrade guide's entry for that release says "What to do". The release range reader and the changelog classifier, reading `CHANGELOG.md` at a tag's commit. | 003 |
| RA-UPD-005 | The update job for level 1, as code and a workflow template: the clone step, the target chooser with every candidate condition, and the issue writer, with a dry-run mode that prints the issue it would write. The import-graph test for `automation/update/`. No schedule is enabled anywhere. | 002, 003, 004 |
| RA-UPD-006 | Level 2: the two jobs, the tree verifier with its fixed deny list, the lock writer, superseding, flake handling and failure handling | 005 |
| RA-UPD-007 | *Owner gate* (a schedule, and Actions minutes in disposable repositories): the seeded-bad-release canary | 006 |
| RA-UPD-008 | *Owner gate* (a schedule, Actions spending and an App in each consumer): AGENTS.md changes 1, 3, 4, 6 and 7 and the control map section; each consumer's check made runnable on CI and made a required check, and its Makefile reading `omit` from the policy; then level 1, followed by level 2, in Owlory and then Gymphant, each enabled by that consumer's owner through a reviewed pull request, with that consumer's App | 007 |
| RA-UPD-009 | Level 3: `update_policy.auto_install_decision` as a pure function with mutation testing, the approval verifier, branch rule and bypass detection, the merge path, suspension, the rollback pull request, and AGENTS.md changes 2 and 5 | 008 |
| RA-UPD-010 | The plugin: the staleness warning in `boundroom-status`, read-only and using the network only when asked, and the person's opt-in documented in the upgrading guide | 001 |
| RA-UPD-011 | `Tools/update_metrics.py`, and the baseline from today's lock histories | 001 |
| RA-UPD-012 | *Owner gate:* level 3 in one consumer, set by its owner, after a bar the owner sets on level 2 evidence: proposed, 20 level 2 pull requests that a person merged unchanged, with no `patch_unverified` and no rollback within 7 days | 009, 011 |
| RA-UPD-013 | *Owner gate,* only if open decision 8 chooses a moving ref: the plugin channel the owner picks there | — |

Merging RA-UPD-002 to 006, 010 and 011 changes nothing in any consumer. Each piece stays inert until a consumer's owner adds the workflow and a policy.

The two consumers need work of their own before level 2 helps them. Owlory has no required status check, so level 3 is unavailable there until one runs its Boundroom check. Gymphant's one required check doesn't run a Boundroom check. The review reported that Gymphant's `make automation-check` needs untracked local files and so fails on a fresh checkout; that wasn't confirmed here, and RA-UPD-008 must confirm a check that runs on CI before either consumer enables level 2.

**Approvals this needs before it can act.** Under AGENTS.md, a schedule is a person's approval, and so are spending and merging into a consumer. So no slice that runs the job on a schedule ships until the owner approves that schedule and its Actions spending (RA-UPD-007 and RA-UPD-008). No auto-merge ships until the owner approves the AGENTS.md changes that allow it, and a consumer's owner sets level 3 (RA-UPD-009 and RA-UPD-012). Until then, the delivered code can only run by hand, in dry-run or against disposable repositories.

## Decisions recorded by #385

The owner approved #385 with no comments, which recorded these decisions. This revision changes none of them.

1. **The levels and their default.** Four levels, all off by default, each set by a reviewed change in the consumer, and level 3 as a separate, time-limited standing approval.
2. **The policy is a new consumer-owned file, not the lock.** The lock stays as it is, and agents and the job change only its `commit` and `imported_at`. The update policy holds no task, queue or memory state, so it isn't a store of record in AGENTS.md's sense. It's configuration, like the queue's `policy` block.
3. **The job is not the agent.** It runs no model, under the consumer's own App.

#385 also proposed doing some slices ahead of P0, to be recorded only if the owner confirmed it in review. The approval had no comment, so that is now open decision 1, and its default is to wait.

## Open decisions for the owner

Each has a recommended default, which holds until the owner decides otherwise.

1. **Ordering.** This is consumer adoption work, which the roadmap puts at P1, behind the P0 gate. The owner's request didn't set its priority. RA-UPD-002 to 006, 010 and 011 are small, inert until a consumer opts in, and don't expand the supervisor, so they could go first. **Default: they wait behind P0** until the owner says otherwise.
2. **Minimum age and cool-off.** 24 hours after a release is published before any of its code runs in a consumer, and 72 hours before level 3 merges it, each with a floor of 24 (proposed). December's three releases in about 27 hours argue against anything shorter.
3. **How long a standing approval lasts.** At most 180 days from its merge (proposed), or no expiry.
4. **Security fixes.** Whether a patch with a "Consumer action" section that is marked as a security fix may be auto-installed. Proposed: no, a person approves it, and level 2 opens it once it is old enough.
5. **The gate on CI.** Always rerun `make reusable-check` at the tag in the consumer's CI (proposed), or design a sync flag that accepts `release.yml`'s attested gate run instead, as a reviewed change to protection 8.
6. **Who adds the workflow to a consumer.** The consumer's owner by hand (today's rule), or the agent through a pull request at level 2 or lower (proposed AGENTS.md changes 4 and 7). Either way, `boundroom-agent` is installed only on Boundroom. Adding a consumer to its installation is the owner's choice. **Default: the owner by hand.**
7. **Withdrawing a release.** How a person marks a published release "do not install". The first version proposed marking it pre-release on GitHub. That flag is a release field any identity with `contents: write` can flip back, `boundroom-agent[bot]` included, so only a process rule would stop the agent from undoing a withdrawal. **Proposed:** a file on Boundroom's `main`, for example `release/withdrawn.json`, listing withdrawn tags with a reason, which the job reads from the clone's `origin/main` on every run. Adding or removing an entry is then a pull request a person approves under the `main` ruleset, and it reaches every consumer on its next run, whatever release it is pinned to. The job also treats a release that is now marked pre-release or draft as not a candidate, so marking one still stops installs at once, but only the file can withdraw one durably. It is release metadata, not a task, queue or memory store.
8. **Following releases in the plugin.** The first version asked whether to add a `release` branch that only `release.yml` may move. **That is infeasible as stated.** A ruleset can't restrict a branch to one workflow: its bypass would have to be the GitHub Actions integration, which means any workflow on any branch, and `boundroom-agent[bot]` has `workflows: write`, so it could push a workflow that moves the branch. Options:
   - keep tag pins and the staleness warning only (**proposed**);
   - move the plugin's catalog entry from a relative path to a source pinned to the newest tag, and have people follow the catalog on `main` with `autoUpdate: true`, so a reviewed pull request after each tag moves everyone. The `main` ruleset would then enforce it, but it changes SPEC-002's install story and adds a pull request per release.
9. **Minor releases at level 3.** Patch only by default, with `minor` as an opt-in in the policy (proposed). Or never minor before 1.0.
10. **Immutable releases (owner action).** Turn on release immutability for Boundroom, so a published release's assets and tag can't be changed (**recommended**). It applies to releases published after it is turned on. The attestation check above catches a replaced archive either way, but only immutability prevents one, and it would also lock withdrawal-by-flag in place, which is one more reason decision 7 uses a file.
11. **Where the plugin's staleness check gets release numbers.** A read-only `git ls-remote --tags` when the person asks (proposed), or shipping the release number into the synced copy as a manifest entry, which would make the check local but changes the manifest.
12. **Rerunning a failed check.** Whether the consumer's App gets `actions: write`, used only by a token minted for one step that reruns a failed required check once, before the job labels a pull request or suspends level 3. That permission also allows dispatching and cancelling the consumer's workflows. **Default: no.** Without it, a person reruns, the job acts on the first failure, and a failure that passes on a person's rerun is counted as a flake, not a regret.
13. **Isolating the release's code in prepare.** Run the release's sync and gate inside a container that gets none of the runner's tokens, so it can't write cache entries or reach the runtime token (**recommended** for Linux runners), or rely on the rule that no write-credentialed workflow in the consumer restores a cache a scheduled run could have written.
14. **Actions spending in consumers.** The job's minutes, estimated under "Cost", are billed in private consumers. Proposed: each consumer's owner approves the spending with the schedule, in the pull request that adds the workflow, and the owner approves it for the canary's disposable repositories.

## Revisions

The independent review of the first version (head `1e0fe1a`) is summarized here, item by item.

| Item | What changed |
| --- | --- |
| B1 | Invariant 1 and the control map row now name the verifier's fixed deny list as the enforcing control; the sync's forbidden list is a second layer; `manifest_changed` refuses level 3 on any manifest change. |
| B2 | The approval is derived from the latest commit that touched the policy, its merged pull request, its author and merger, and the approver's admin role, dated from the merge; `approved_on` is gone; the residual risk of a shared login is stated. |
| B3 | No caches; publish recomputes everything, uses no prepare output and builds the tree from the archive; `persist-credentials: false`; the App key in a default-branch-only environment; per-run scoped tokens; the residual cache risk and open decision 13. |
| B4 | A minimum age and the withdrawal check before any release code runs; level 1 and publish run only the consumer's vendored script, read-only; "What the design trusts" states that the split protects write credentials, not confidentiality. |
| S1 | `gh attestation verify` bound to the tag ref, commit digest, signer workflow and hosted runners; immutable releases recommended (decision 10) and recorded as a gap in the control map; the trust roots stated. |
| S2 | Changelog sections read from `CHANGELOG.md` at the tag's commit; withdrawal moved to a file on `main` (decision 7); candidates cross-checked against the releases API. |
| S3 | The clone step is specified; the job's own `origin/main` check fails closed. |
| S4 | Candidates must descend from the pin (`not_descendant`). |
| S5 | `head_not_job_commit` replaced by re-verifying the head tree at merge time (`head_unverified`); a unique branch per run. |
| S6 | `updater_changed` covers the import graph, both sync scripts, the manifest and the schema, with an import test; template drift is reported instead. |
| S7 | The verifier compares trees, file modes and the deny list, refuses symlinks and gitlinks, and allows omitted-component removals. |
| S8 | The Boundroom check must be a required check pinned to the GitHub Actions integration; the policy gains `runtime` and a structured `consumer_check`; each consumer's CI-runnable check is RA-UPD-008 work. |
| S9 | App permissions exclude `workflows`; `app_can_bypass`; level 2 and up need a pull request rule; the ITIL and SOC 2 framing is corrected. |
| S10 | AGENTS.md changes 5 to 7 amend the three contradicting rules. |
| S11 | The target is the newest allowed candidate descending from the pin; the 20-install bound is stated; RA-UPD-012 is gated on level 2 pull requests merged unchanged. |
| S12 | The plugin check needs Boundroom's tags, so it uses the network only when asked (decision 11). |
| S13 | Ordering is open decision 1, defaulting to waiting behind P0. |
| S14 | The `release` branch is marked infeasible as stated (decision 8). |
| S15 | One in-job gate rerun, no rerun for a SHA already failed, flakes counted apart, and check reruns as decision 12. |
| S16 | Gate runs counted correctly, prepare runs `--sync` once, and Actions spending is an owner gate (decision 14). |
