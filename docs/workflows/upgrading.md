# Upgrading, version skew and rolling back

This page is the product roadmap's RA-PROD-106. A consumer runs three pieces of Boundroom, each pinned separately, and they can be at different versions. It explains how to see which versions you have, which combinations work, how to move to a new release and how to go back.

## The three pieces

| Piece | Where its version comes from | How to see it |
| --- | --- | --- |
| **The synced copy** in the consumer: `automation/supervisor/`, the schemas, the prompts and the other manifest-owned files | The commit it was synced from, recorded in the consumer's lock (`automation/boundroom.lock`, or `automation/repo-automation.lock` in a consumer that adopted before 0.3.0) | The lock's `commit`, compared with `git -C <boundroom-checkout> rev-parse '<tag>^{commit}'` |
| **The plugin** in each person's Claude Code, Codex or Hermes | The release tag its marketplace was added from | `claude plugin list`, which shows the plugin name and version |
| **The canonical checkout** you sync from | The tag or commit you checked out | `git describe --tags` in that checkout |

The synced copy is the authority, as [SPEC-002](../architecture/agent-plugin.md) says: the plugin's skills run whatever copy the repository has. So the plugin and the copy can differ, and the skills are written to cope.

## Which combinations work

| Plugin | Synced copy | What happens |
| --- | --- | --- |
| Newer than the copy | Older | Each skill checks for what it needs and stops with a clear message instead of guessing: `boundroom-run-next` stops if `run_next.py --help` doesn't list `--single-slice`, and the settings skill proposed in SPEC-008 stops if `settings_view.py` isn't there. Sync the copy forward. |
| Older than the copy | Newer | The skills are written to keep working: a release that removes a flag or behavior an earlier skill relies on is a minor release and says so in its notes. A newer copy's additions are simply unused until the plugin is updated. |
| `repo-automation@repo-automation` (before 0.3.0) | 0.3.0 or later | Works. 0.3.0 kept the old names working (see [SPEC-005](../architecture/boundroom-rename.md)). Move the plugin when convenient. |
| `boundroom@boundroom` (0.3.0 or later) | Before 0.3.0 | Works for the skills both versions share. The copy ignores `BOUNDROOM_*` variables, so set the old `REPO_AUTOMATION_*` names or, better, sync the copy forward. |

A **stale pin** is a lock whose `commit` is older than the latest release. It isn't an error, and nothing updates it automatically: every sync starts from a person's request (AGENTS.md, Consumer Repositories).

## Check your pin

From a Boundroom checkout, run:

```bash
Tools/boundroom-sync.sh --status --target <consumer> --desired <tag-or-sha>
```

It is read-only and changes no file, the lock included. It reports:

- which lock the consumer has, and its `commit`, `remote`, `repository` and `imported_at`;
- whether the pin matches the ref you pass as `--desired`;
- drift: the same manifest comparison `--check` makes, against the checkout as it is. When the checkout is at the pinned commit, this tells you whether the synced files match the pin. When it is at another commit, it lists what a sync to that commit would change;
- whether the consumer's Git worktree is clean;
- the commands to reproduce the pinned check, to update to `--desired` and to roll back to the previous pin in the lock's Git history. It prints them and runs none of them.

It exits 0 when everything matches and 1 when something needs attention. The last line says what.

To ask whether a newer release exists, pass `--desired latest`. It takes the newest `vMAJOR.MINOR.PATCH` tag in the Boundroom checkout, compared as numbers (`v0.10.0` is newer than `v0.9.0`), and leaves out prereleases. It reads only the tags already fetched, so run `git fetch --tags` there first, and fetch `origin/main` too: a newest tag that isn't on `origin/main` is flagged, because a published release always is, and without `origin/main` the report says it can't verify that. An annotated tag resolves to its commit. `latest` is a keyword here, so a branch or tag named `latest` is never what it picks. The report names the tag it chose, `desired: latest -> v0.8.0 -> <sha>`, and the update command pins that tag's full SHA, so the `--check` and `--sync` that follow are the same pinned, gated commands as for any other ref. When the pin already contains that release, as a later commit on `main` does, the report says the pin is ahead of the latest release and prints no update, so it never suggests a downgrade; to go back to an older release, name it with `--desired <tag>`. The exit code means what it always does: 1 is "attention needed", which includes being behind but also drift or a checkout that isn't at the pin. A scheduled job looking for stale pins should read the `pin vs desired:` line (`differs` means behind), or check the pin out first so drift and the exit code describe the pin. Acting on the result, by syncing and opening a pull request, still starts from a person's request, and the consumer's owner still approves the merge.

## Verifying a release

From v0.5.0, each release archive carries signed build provenance. Before you sync, you can check that GitHub's release workflow built the archive from this repository, at the tag's commit:

```bash
gh release download <tag> -R raelldottin/boundroom
gh attestation verify boundroom-<tag>.tar.gz --repo raelldottin/boundroom \
  --signer-workflow raelldottin/boundroom/.github/workflows/release.yml
sha256sum -c boundroom-<tag>.tar.gz.sha256
```

`gh attestation verify` prints the commit the archive was built from. It should be the commit the tag points to, which is what you pass to the sync as `--pin`. Releases up to v0.4.0 have no attestation, so for those the checksum is the check. The sync itself still runs from a checkout of the tag, with all its protections.

From the same release, `boundroom-<tag>.cdx.json` is a CycloneDX bill of materials: Boundroom's dependencies and its extras, at the versions in the tag's `uv.lock`. It leaves out the development tools, which the archive doesn't ship. The release workflow signs the file, so check the copy you downloaded the same way:

```bash
gh release download <tag> -R raelldottin/boundroom -p 'boundroom-<tag>.cdx.json'
gh attestation verify boundroom-<tag>.cdx.json --repo raelldottin/boundroom \
  --signer-workflow raelldottin/boundroom/.github/workflows/release.yml
```

The SBOM is also attested against the archive, as a CycloneDX predicate (`--predicate-type https://cyclonedx.org/bom` on the archive), for tools that read SBOMs from attestations.

## Moving to a new release

1. **Read the release notes** for every tag between your pin and the target. Each release's notes are its section of the [changelog](https://github.com/raelldottin/boundroom/blob/main/CHANGELOG.md). A minor release (`0.x.0`) may rename or remove something; a patch release doesn't. The [compatibility and deprecation policy](../reference/compatibility.md) says exactly what each may change, and lists what is deprecated now.
2. **Check out the tag** in a clean Boundroom checkout and take its full commit SHA. To confirm the release came from this repository's release workflow, [verify it](#verifying-a-release) first.
3. **Check, then sync, through a pull request** in the consumer, with the plugin's `boundroom-sync` skill or the same commands by hand. `--check` first; `--sync` only after a person says go; the lock's `commit` and `imported_at` updated in the same commit, and nothing else in the lock.
4. **Run the consumer's own check** (Owlory: `make repo-automation-check`) and let its required checks run on the pull request. The consumer's owner approves and merges it.
5. **Update the plugin** to the same tag, if you use it: change the marketplace source to the new tag, then update the plugin. Only a rename, as in 0.3.0, needs an uninstall and reinstall.

### From 0.7.2 to 0.8.0 (a bounded runner without a profile, a run log in every report, optional slice fields)

Sync as usual. What a consumer needs to know:

- **A Claude Code runner with no runner profile is bounded.** `run_agent.sh` launched directly, or a supervised run with only `BOUNDROOM_CLAUDE_PERMISSION_MODE` set, now starts in `acceptEdits` with a $5 `--max-budget-usd` cap, where before it ran in `bypassPermissions` with no cap. A run under a profile, including the default `bounded`, is unchanged. **What to do:** if such a run needs more, allow it in your own Claude Code settings or run it under the supervisor's profiles. To get the old mode back, set `BOUNDROOM_CLAUDE_PERMISSION_MODE=bypassPermissions`, and to raise the cap, set `BOUNDROOM_CLAUDE_RUNNER_BUDGET_USD`. The cap can't be turned off.
- **Every report has a `slice_run` block** with the run's start, finish and duration, and the runner's exit code, seconds, and Claude Code's `cost_usd` and `turns`. A Claude Code runner under the supervisor now writes its result as JSON to the file in `BOUNDROOM_CLAUDE_RUNNER_RESULT_FILE`, and the supervisor prints the result's text where Claude Code printed it before. A custom agent command doesn't use the variable, so its reports have no cost.
- **Three optional slice fields,** `acceptance_criteria`, `edge_cases` and `non_goals`, reach the runner through the context bundle. `automation/prompts` is a template directory, so a sync keeps your own `slice.md`. **What to do, optionally:** add the `__SLICE_BRIEF__` line after `notes` in your `slice.md` to show the fields in the slice brief too.
- **An invalid queue stops with `stop:` and exit 2** instead of a traceback with exit 1. A script that read exit 1 for an invalid queue should read 2.

See the [changelog](https://github.com/raelldottin/boundroom/blob/main/CHANGELOG.md) for the fixes and the faster previous-handoff lookup.

### From 0.7.1 to 0.7.2 (fixes only)

Sync as usual; nothing a consumer configures changes. The synced files now pass pyright in basic mode. The synced tests that need pytest or the `boundroom[telemetry]` extra now skip without them, where they used to fail.

`automation/examples` is a template directory, so a sync never replaces an existing `demo_reject.py`. If you hold it from v0.6.0 to v0.7.1 and type-check it with pyright, delete it before syncing v0.7.2.

### From 0.7.0 to 0.7.1 (fixes only)

Sync as usual; nothing a consumer configures changes. The synced tests now pass in a consumer whose `automation/examples` differs from Boundroom's, such as an example queue from before v0.7.0 or renamed example slices. They read Boundroom's example queue and handoff from `automation/tests/fixtures/examples/`, which the sync adds, and check only that the consumer's own examples still validate. If you synced v0.7.0 and its synced tests failed for that reason, sync v0.7.1 instead.

### From 0.6.x to 0.7.0 (the old names are removed, a queue decides runner attribution)

- **Change the old names before you sync.** The `REPO_AUTOMATION_*` variables from before 0.3.0, `OWLORY_CODEX_BIN`, the old `REPO_AUTOMATION_SUPERVISOR_*` and `OWLORY_SUPERVISOR_*` exports and the manifest key `allow_owlory_specific` were removed in v0.7.0. A run stops with exit 78 when one of the variables is still set and its `BOUNDROOM_*` name isn't. [Old names removed in v0.7.0](#old-names-removed-in-v070) lists each replacement and what to change.
- **No patch release after the removal.** `Tools/check_plugin_version.py` refuses a tag below a release main has already removed something in, so the next release from `main` is v0.7.0 or later.
- **Runner attribution is the queue's choice.** The new `policy.runner_attribution` decides whether a Claude Code runner under a runner profile adds its `Co-Authored-By` trailer, pull request text and session link. Absent or `true`, the supervisor writes nothing about attribution, so it is left to Claude Code's own settings, as in v0.6.0. A repository that refuses agent trailers, in a hook or a required check, sets `"runner_attribution": false` in its queue's `policy` (or its Kanban overlay's), through a reviewed change.
- **More lanes can start.** Lane admission no longer holds a slice for sharing only supervisor-owned paths, such as the queue file and `automation/handoffs/`. A queue with `max_lanes` above 1 may now run more lanes at once: check `run_lanes --dry-run` after the sync, and mark `"exclusive": true` on slices that share something the path check can't see, such as a simulator, a fixed port, a cache or a database.

### From 0.5.3 to 0.6.0 (supervised lanes, a narrowed scope gate, security fixes)

Sync as usual. What's new, and what a consumer needs to do:

- **New directories in the sync.** It now ships `automation/ontology/` and `automation/vocabulary/`, which the supervisor imports, and `automation/.gitignore` (ignores Python bytecode; an existing one is kept). It also copies `automation/examples/demo_reject.py` once, as a template. **What to do:** a tool of your own that copies `automation/supervisor/`, `automation/schemas/` and `automation/context/` somewhere must copy `automation/ontology/` too.
- **Supervised lanes, off until a queue turns them on.** `automation/supervisor/run_lanes.py` is new ([reference](../reference/run-lanes.md)). A queue without `policy.max_lanes` runs one lane at a time, and no queue enables `delegation`; doing either is a spend change a person approves. `run_next` is unchanged for a slice without `delegation`.
- **The plugin's new `boundroom-run-lanes` skill** reaches you only when you update the plugin to `v0.6.0` (step 5 above).
- **The deprecated names were kept.** The `REPO_AUTOMATION_*` and `OWLORY_*` variables and the `allow_owlory_specific` manifest key were to stop working in this release. They were kept through v0.6.x instead, and removed in v0.7.0 (see [Old names removed in v0.7.0](#old-names-removed-in-v070)). Moving to their replacements is still the thing to do.
- **A runner profile with a single-star owned entry,** such as `automation/handoffs/*`, now lets the runner write its own handoff: the entry is denied file by file, as `automation/handoffs/` already was.

The narrowed gate and the other behavior changes:

A narrowed gate, under the compatibility policy's [security exception](../reference/compatibility.md#what-a-consumer-depends-on): a slice that changes any supervisor-owned path now fails as out of scope, wherever the path is and even inside the slice's `allowed_paths`, under `run_next`, `run_lanes` and `evaluate_handoff.py`. The run's own handoff, and the queue file as `run_next`'s claim wrote it, are the only exceptions. **What to do:** move any output a slice writes under an owned path to its `allowed_paths`, take owned paths out of `allowed_paths`, and have runners commit with `git add <path>` and `git commit -m`, not `git add -A` or `git commit -a`, which would commit the claim's queue write. You may edit the queue while a run goes on, and the decision report notes the edit. An edit that changes nothing the run could start next, such as a note on a done slice that no queued slice depends on, lets the run go on; one that adds or removes any slice, or changes a slice the run could still select or a slice such a slice depends on, stops the run for review, and the next run reads the edited queue. An edit to the queue's policy, to the running slice's own entry or to the status of a slice it depends on fails that slice. A queue whose `supervisor_owned_paths` has an entry naming the whole repository (`.`, `./`, `**`, `/**`) no longer loads: name the paths the supervisor owns instead. Nor does a queue or Kanban overlay whose `allowed_paths` or `supervisor_owned_paths` names a place outside the repository: an absolute path, one starting with `~/`, or one that climbs out with `..`. Write each relative to the repository's root. `run_lanes` needs Git 2.46 or later and exits 78 on an older one: install a newer Git, for example with your system's package manager or with [mise](https://mise.jdx.dev/getting-started.html). `run_next` also refuses a slice with `delegation` (exit 78), and `evaluate_handoff.py` rejects one whose contract at `--base-sha` has it (exit 1): run it with `run_lanes.py`. `evaluate_handoff.py` also rejects a handoff whose `status` is `blocked` or `failed` (exit 1), where before it could accept one and, without `--dry-run`, mark the slice `done`. Its report's `queue_status` is the handoff's own status, as `run_next` records it, and the queue is left as it was. **What to do:** close a slice with `evaluate_handoff.py` only from a handoff that reports `done`. If a script read exit 0 from a handoff that said `blocked` or `failed`, finish the work and write a `done` handoff, or record the slice's status through a reviewed change to the queue. See the [changelog](https://github.com/raelldottin/boundroom/blob/main/CHANGELOG.md).

### From 0.5.2 to 0.5.3 (fixes, and one opt-in benchmark flag)

Sync as usual. What a run does differently:

- A prompt `run_next` can't render now stops the run with exit 2 before it claims the slice, under `--dry-run` too, where before the slice was claimed and marked `failed`. **What to do:**
    1. After you commit the sync, run `python3 automation/supervisor/run_next.py --dry-run`. If it prints its report and exits 0, the prompt rendered.
    2. If it prints `stop: no eligible queued slice found`, it checked no prompt. The sync never replaces an existing `automation/prompts/slice.md`, so compare its `__PLACEHOLDER__` names with those in the release's copy (`git show v0.5.3:automation/prompts/slice.md` in your Boundroom checkout).
    3. If it stops with exit 2, with `unknown_prompt_placeholder`, `prompt_fragment_unreadable`, a `runner_rules_*` code, or a dirty tree (checked before the prompt), see the [troubleshooting guide](../reference/troubleshooting.md).
- `evaluate_handoff` accepts a handoff the runner committed in its own commit, as `run_next` already did.
- The benchmark's `lanes` command has a new `--judge` stop gate. Without the flag, a benchmark run is unchanged. A consumer that leaves out the benchmark (`--omit benchmark`) gets nothing new. See [the benchmark guide](effectiveness-benchmark.md#stopping-when-the-code-is-good-enough-judge).

### From 0.5.1 to 0.5.2 (fixes only)

Sync as usual. One fix can change what lands in a runner's commits; see the second item. What a run does differently:

- A consumer that type-checks the synced code without the `telemetry` extra no longer gets pyright errors in `telemetry.py`.
- A bounded runner may `git add` its own handoff when it lies in the repository, wherever its directory is. **What to do:** if you don't want handoffs committed, gitignore the handoff directory; otherwise the runner may now commit each handoff with its work. A consumer that tracks handoffs can take the handoff directory out of every slice's `allowed_paths`. Then any other file a run writes there fails the slice: by v0.5.1's stray-file check when the queue owns the directory, and by the scope check otherwise.
- The run's own handoff is never out of scope. A slice with a manual proof no longer fails when the runner commits its handoff after the proof: the supervisor accepts a proof for HEAD's parent when HEAD is a commit that changed only the handoff.
- A handoff written outside the repository can be written under the bounded profile.

### From 0.5.0 to 0.5.1 (fixes only)

Sync as usual. Two fixes change what a run does:

- Under the default `bounded` runner profile, a runner can now write its handoff when the queue owns the handoff directory, as `automation/handoffs/` is in the example queue. In 0.5.0 such a slice always ended with no handoff.
- A run that writes any other file in that directory, such as another slice's handoff, now fails as out of scope. This holds for every runner and profile. Before, the scope check skipped supervisor-owned paths, so a runner outside the `bounded` profile could write there unnoticed. This is a restriction under the compatibility policy's [security exception](../reference/compatibility.md#what-a-consumer-depends-on). **What to do:** if a runner writes anything besides its handoff in that directory, have it write that output under the slice's `allowed_paths` instead. In 0.5.1 to 0.5.3 the check skips a slice's own `allowed_paths`, so a slice that lists the handoff directory there can still write any file in it; the release after 0.5.3 no longer does (see below). Remove that entry, since from 0.5.1 the handoff stays writable without it. Nothing else in the consumer changes.

`REPO_AUTOMATION_CLAUDE_PERMISSION_MODE`, set alone, overrides the runner profile again, through v0.6.x; it was removed in v0.7.0. Telemetry's `service.version` in a consumer is the Boundroom commit its lock pins, or `unknown` when the lock names no full commit SHA. See the [changelog](https://github.com/raelldottin/boundroom/blob/main/CHANGELOG.md).

### From 0.4.x to 0.5.0 (a generic runner prompt)

The shipped `automation/prompts/base.md` no longer carries Owlory's layer rules (SPEC-009 RA-ENT-001). A repository's own rules now live in `automation/runner-rules.md`, which the repository owns and the sync never writes. The supervisor adds it to every runner prompt under "Repository Rules". See [repository runner rules](boundroom.md#repository-runner-rules).

`base.md` is a template entry, so a sync keeps the copy a consumer already has, and its runners see no change until the consumer moves over:

1. **Write `automation/runner-rules.md` first, in its own pull request.** It is the consumer's own change, not part of a sync. A sync pull request carries only the sync result and the lock pin. For Owlory, the file holds the rules its `base.md` has under "Ownership Rules": product rules in `owlory_xcode/Owlory/Core/Domain/`, application orchestration in `owlory_xcode/Owlory/Core/Application/`, and persistence, framework adapters and infrastructure behind their boundary layers.
2. **Then take the generic `base.md`.** Either replace it by hand with the shipped copy, or sync with `--force-templates`, which rewrites every template file, including a customized `slice.md` and the examples.

Until step 2, the old `base.md` and the new rules file both reach the runner, which repeats the rules but doesn't conflict. To roll back, restore the previous `base.md`; the rules file can stay.

#### Old names removed in v0.7.0

SPEC-009 RA-ENT-002 retired the names from before the 0.3.0 rename and the ones Owlory used. They warned from v0.5.0 through v0.6.x, and were removed in v0.7.0, as the [compatibility policy](../reference/compatibility.md#removed) records. Change them before you sync v0.7.0 or later:

- **Variables you set.** `run_next.py`, `run_lanes.py` and `automation/supervisor/run_agent.sh` stop with exit 78 when one of the old names is set and its `BOUNDROOM_*` name isn't, naming the replacement, because ignoring it would run a different runner, executable or mode than you chose. Beside its new name, an old one was already ignored, so it only warns. Rename them in your shell profile, CI and launchers. `python3 automation/supervisor/settings_view.py` lists any still set.
- **Variables the supervisor sets for its runner.** It no longer exports the old `REPO_AUTOMATION_SUPERVISOR_*` and `OWLORY_SUPERVISOR_*` names. A script a runner calls must read `BOUNDROOM_SUPERVISOR_*`; the old names are now unset.
- **The manifest key `allow_owlory_specific`.** `Tools/boundroom-sync.sh` refuses a manifest entry that sets it, whatever its value. Boundroom's own manifest doesn't; a test or a tool of yours that builds a manifest with it must drop it.

| Old name | Replacement | From v0.7.0 |
| --- | --- | --- |
| `REPO_AUTOMATION_AGENT_RUNNER` | `BOUNDROOM_AGENT_RUNNER` | Refused, with exit 78, when the new name is unset; a warning when it is set. |
| `REPO_AUTOMATION_CLAUDE_PERMISSION_MODE` | `BOUNDROOM_CLAUDE_PERMISSION_MODE` | Refused, with exit 78, when the new name is unset; a warning when it is set. |
| `REPO_AUTOMATION_CODEX_BIN` | `BOUNDROOM_CODEX_BIN` | Refused, with exit 78, when the new name is unset; a warning when it is set. |
| `OWLORY_CODEX_BIN` | `BOUNDROOM_CODEX_BIN` | Refused, with exit 78, when the new name is unset; a warning when it is set. |
| `REPO_AUTOMATION_CLAUDE_BIN` | `BOUNDROOM_CLAUDE_BIN` | Refused, with exit 78, when the new name is unset; a warning when it is set. |
| `REPO_AUTOMATION_HERMES_BIN` | `BOUNDROOM_HERMES_BIN` | Refused, with exit 78, when the new name is unset; a warning when it is set. |
| `REPO_AUTOMATION_HERMES_TRANSPORT` | `BOUNDROOM_HERMES_TRANSPORT` | Refused, with exit 78, when the new name is unset; a warning when it is set. |
| `REPO_AUTOMATION_HERMES_MAX_TURNS` | `BOUNDROOM_HERMES_MAX_TURNS` | Refused, with exit 78, when the new name is unset; a warning when it is set. |
| `REPO_AUTOMATION_HERMES_PYTHON` | `BOUNDROOM_HERMES_PYTHON` | Refused, with exit 78, when the new name is unset; a warning when it is set. |
| `REPO_AUTOMATION_HERMES_USAGE_DIR` | `BOUNDROOM_HERMES_USAGE_DIR` | Refused, with exit 78, when the new name is unset; a warning when it is set. |
| `REPO_AUTOMATION_HERMES_SANDBOX_IMAGE` | `BOUNDROOM_HERMES_SANDBOX_IMAGE` | Refused, with exit 78, when the new name is unset; a warning when it is set. |
| `REPO_AUTOMATION_SUPERVISOR_CONTEXT_FILE` | `BOUNDROOM_SUPERVISOR_CONTEXT_FILE` | No longer set by the supervisor; read the new name. |
| `OWLORY_SUPERVISOR_CONTEXT_FILE` | `BOUNDROOM_SUPERVISOR_CONTEXT_FILE` | No longer set by the supervisor; read the new name. |
| `REPO_AUTOMATION_SUPERVISOR_HANDOFF_FILE` | `BOUNDROOM_SUPERVISOR_HANDOFF_FILE` | No longer set by the supervisor; read the new name. |
| `OWLORY_SUPERVISOR_HANDOFF_FILE` | `BOUNDROOM_SUPERVISOR_HANDOFF_FILE` | No longer set by the supervisor; read the new name. |
| `REPO_AUTOMATION_SUPERVISOR_SLICE_ID` | `BOUNDROOM_SUPERVISOR_SLICE_ID` | No longer set by the supervisor; read the new name. |
| `OWLORY_SUPERVISOR_SLICE_ID` | `BOUNDROOM_SUPERVISOR_SLICE_ID` | No longer set by the supervisor; read the new name. |
| `REPO_AUTOMATION_SANDBOX_PROBE_COMMAND` | `BOUNDROOM_SANDBOX_PROBE_COMMAND` | Refused, with exit 78, when the new name is unset; a warning when it is set. |

#### The sync writes only where Boundroom lives

`Tools/boundroom-sync.sh` used to refuse a list of Owlory's own paths, such as `owlory_xcode/` and `localization/`, and let a manifest entry opt out with `allow_owlory_specific`. Now:

- **An import writes only under `automation/` and `docs/workflows/`, and to `THIRD-PARTY-NOTICES.md`, `Tools/boundroom-sync.sh` and `Tools/repo-automation-sync.sh`.** Any other destination is refused, which protects every consumer's own code without naming it. The shipped manifest writes nowhere else.
- **The queue, handoffs, proofs, smoke results, the lock and `automation/runner-rules.md` stay refused** inside those places, as before.
- **`allow_owlory_specific` no longer opts out of anything.** Through v0.6.x an entry that set it was checked like any other, with a warning. The key was removed in v0.7.0, and the sync now refuses an entry that sets it.

#### Telemetry and removed services

- **Telemetry's service name is now `boundroom`**, not `boundroom-supervisor`. A collector rule, query or dashboard that selects `service.name="boundroom-supervisor"` matches nothing after the upgrade, so change it to `boundroom`. The [example dashboard](https://github.com/raelldottin/boundroom/blob/main/automation/examples/telemetry/README.md) already uses the new name.
- **OTLP settings from your shell no longer reach the endpoint.** Boundroom now builds its exporters with every `OTEL_*` variable hidden, so `OTEL_EXPORTER_OTLP_HEADERS`, `OTEL_EXPORTER_OTLP_CERTIFICATE` and `OTEL_EXPORTER_OTLP_COMPRESSION` stop applying. If your collector needs a token, set it with `BOUNDROOM_TELEMETRY_HEADERS` or the operator file's `headers` key. Boundroom has no setting for a certificate or for compression. A failed export doesn't stop a run, so check that spans still arrive after the upgrade.
- **Discord and Slack support is gone**, with the knowledge-loop contracts. They lived only in Boundroom's own checkout, and the sync never delivered them, so a consumer has nothing to change. Nothing replaces them.

### From 0.3.x to 0.4.0 (a safer Claude runner by default)

0.4.0 changes one default and adds opt-in features. Nothing a consumer depends on is renamed or removed.

- **The Claude Code runner starts in the `bounded` profile** (SPEC-008 RA-SET-010). That means `dontAsk`, the slice's own allowlist, and the sandbox with `failIfUnavailable`, whatever mode the parent session runs in. Before 0.4.0 it ran in `bypassPermissions`. There are three ways to keep the old behavior:
  - `BOUNDROOM_CLAUDE_PERMISSION_MODE` still overrides the profile when it is set alone;
  - `BOUNDROOM_CLAUDE_PROFILE=unbounded` with `BOUNDROOM_CLAUDE_ISOLATED=1` restores it, where the run really is in a container or VM;
  - `--runner-profile` picks another profile for one run.
  The runner prompt now lists what the runner may run. A slice the allowlist can't finish ends `blocked` through the usual gates.
- **Telemetry is available and off by default** (SPEC-006). Nothing is traced unless you choose a mode and a destination, with `--telemetry` and its flags, `BOUNDROOM_TELEMETRY*` variables, or your operator file under `~/.config/boundroom/`. A repository can only narrow it.
- **Settings you can read** (SPEC-008):
  - `python3 automation/supervisor/settings_view.py` (`--all`, `--json`, `--explain <id>`);
  - the generated [settings reference](../reference/settings.md);
  - the plugin's `boundroom-settings` skill;
  - `userConfig` options for the runner profile and its ceiling, and for telemetry's mode, capture and runner level, none with a default. Destinations stay in your own files and variables.
- **New read-only reports:**
  - `operator_status.py`, the version, pin, queue mode, next slice and refusal reasons;
  - `Tools/boundroom-sync.sh --status`, a consumer's pin and drift;
  - `handoff_summary.py`, a handoff's review summary.
  `run_next.py` also records the slice's base and head commits and can append reports to a `--report-file`.

To roll back, sync the consumer to its previous pin, as above. Moving the plugin is a marketplace-source change to the new tag, with no reinstall.

### From 0.2.x to 0.3.0 (the rename)

0.3.0 renamed the product from repo-automation to Boundroom. Everything a consumer already depended on keeps working under its old name in 0.3.0:

- `Tools/repo-automation-sync.sh` is a stub that runs `Tools/boundroom-sync.sh`, so a consumer `Makefile` that names the old path keeps working.
- `REPO_AUTOMATION_*` variables are read when their `BOUNDROOM_*` names are unset.
- The supervisor still exports `REPO_AUTOMATION_SUPERVISOR_*` to agents.
- The consumer's lock keeps its old name, `automation/repo-automation.lock`. Renaming it is the consumer owner's change.

Two steps need a person:

- **The consumer's lock `remote`.** The repository is now `raelldottin/boundroom`, and the sync compares `--expect-remote` with the source's origin exactly, so a lock that still names `raelldottin/repo-automation` is refused. The consumer's owner updates that field; agents may not.
- **The plugin.** `repo-automation@repo-automation` keeps working at its old tag. To move: `claude plugin uninstall repo-automation@repo-automation`, `claude plugin marketplace remove repo-automation`, `claude plugin marketplace add raelldottin/boundroom@v0.3.0`, `claude plugin install boundroom@boundroom`. SPEC-005 lists the Codex and Hermes steps.

## Rolling back

A rollback is an ordinary sync to an older tag, through the same pull request path:

1. Check out the previous tag in a clean Boundroom checkout and take its full SHA.
2. `--check`, then `--sync` against the consumer on a new branch, and set the lock's `commit` back to that SHA.
3. Run the consumer's check and land the pull request after its owner approves.

Rolling back across 0.3.0 removes `Tools/boundroom-sync.sh` from the manifest, but the consumer keeps the file: the sync never deletes a single-file entry. That is harmless, and the consumer's owner may remove it.

For the plugin, add the marketplace from the older tag and update or reinstall the plugin. Released tags and their assets are never moved or edited, so an older tag always means the same files (see `docs/workflows/boundroom.md`, Releases).

## What to report when something doesn't match

If a skill stops with "the synced copy is too old", or the consumer's check reports drift you didn't expect, report:

- the lock's `commit` (`--status` prints it);
- the plugin's version from `claude plugin list`;
- the tag you meant to sync;
- the output of `Tools/boundroom-sync.sh --check` against that tag.

Those four facts are enough to tell skew from a real defect.
