---
name: boundroom-sync
description: Update a consumer repository's synced copy of Boundroom from a released tag or pinned commit, through the existing sync script and a pull request in that consumer. Checks for drift first and changes nothing without the user's go-ahead. Use when asked to adopt, update or sync Boundroom in a repository.
license: GPL-2.0-only
---

# Sync a consumer

Boundroom reaches a consumer only through `Tools/boundroom-sync.sh`, from a released tag or a pinned commit, and the result lands through a pull request in the consumer. This skill follows that path. It never delivers files any other way.

## What you need

- A clean local checkout of Boundroom, at the release tag or commit the user names. This is the source. Run the script from that checkout, not from the consumer's copy.
- The full 40-character commit SHA of that tag or commit.
- The consumer repository's path, on a new branch, never its default branch.

If any of these is missing or unclear, ask.

## 1. Check first

From the Boundroom checkout, at the tag or commit the user names, show where the consumer stands:

```bash
Tools/boundroom-sync.sh --status --target <consumer-path> --desired <tag-or-full-sha> --expect-remote https://github.com/raelldottin/boundroom.git
```

If the user asks for the latest release without naming it, run `git fetch --tags` in the Boundroom checkout and pass `--desired latest`: the report's `desired: latest -> <tag> -> <sha>` line names the release and its full SHA. Check out that tag and use that SHA as the pin from here on. If the report says the tag isn't on `origin/main`, or that it can't verify it, stop and ask. If it says the pin is ahead of the latest release, the consumer needs no update: report that and stop, and never sync it back to the older tag unless the user names that tag.

`--status` is read-only. It reports the consumer's lock and the commit it pins, whether that pin matches `--desired`, the drift between the consumer's synced files and the checkout, and whether the consumer's worktree is clean. It prints the commands to update and to roll back, and runs none of them. Show the user its report. If the consumer's worktree is dirty, stop and let the user deal with it.

Then run the pinned check:

```bash
Tools/boundroom-sync.sh --check --target <consumer-path> --pin <full-sha> --expect-remote https://github.com/raelldottin/boundroom.git
```

`--check` reports drift and changes nothing. The script refuses a dirty source, a source at a different commit than the pin, a source with the wrong origin, or a source that fails its own quality gate. Report what it says. Don't bypass a refusal, and never use `--allow-unverified-source` here.

A consumer may leave out an optional component, such as the benchmark, with `--omit <component>`. Its own sync command, usually in its Makefile, shows whether it does. If you can't tell, ask the user. Pass the same `--omit` flags to `--status`, `--check` and `--sync`. Without them, the check reports the component as missing and the sync puts it back.

## 2. Sync only after the user says go

Show the user the status and drift reports and wait for an explicit yes. Then run the same command with `--sync` in place of `--check`.

## 3. Update the consumer's lock pin, if it keeps one

The script never writes `automation/repo-automation.lock`. It refuses that destination, because the consumer's `make` reads the pin from it and runs what the pin names. A consumer that keeps a lock checks its vendored files against that pin before a push, so the sync can't be pushed under the old pin.

If the lock exists, show the user the change: `commit` becomes the full SHA you passed as `--pin`, and `imported_at` becomes the import time, in the format the file already uses. Make the change only after the user says yes. Change those two fields and nothing else; never `remote` or `repository`. Then run the consumer's own check, such as `make repo-automation-check`, and report what it says.

## 4. Land it through a pull request

In the consumer, commit exactly the synced files, and the lock if you updated it, in one commit on the new branch and open a pull request against its default branch. Name the Boundroom tag or commit in the description. Don't push to the consumer's default branch.

Merging is the consumer owner's decision. Report the pull request's number, its head commit and its checks, and say which failing checks are not required. Merge it only if the owner then approves merging that pull request by number, and only once its required checks have passed. Pin the merge to the approved head with `gh pr merge <number> --match-head-commit <sha>`, use a merge method the consumer allows, and never use an admin override. If the head changes after the approval, ask again.

Synced files include `automation/COPYING`, the GPL-2.0 text that covers them. Leave it in place.
