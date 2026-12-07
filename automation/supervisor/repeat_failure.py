"""Refuse to start a slice whose last two attempts failed the same way, when nothing has changed since.

A failed slice that a person or an outer loop puts back in the queue can fail the same way again,
each attempt spending a full runner session. Before ``run_next`` claims a slice (``run_lanes`` too,
through ``run_next.slice_steps``), ``check`` compares the slice's last two attempts. When both
reported ``failed`` with the same ``validations_failed`` and ``files_touched``, and nothing that could
change the outcome has changed since the latest one was claimed, the run stops with
``stop: repeated failure`` and starts no runner. ``--allow-repeat-failure`` runs the slice anyway.

The evidence is what the repository already keeps. Nothing new is recorded:

- an attempt is a handoff in the handoff directory under the name the supervisor gave it when it
  claimed the slice, ``<claim time>-<slice>.json`` (``policy.make_handoff_filename``). The name
  orders the attempts and dates each claim. An attempt that left no handoff, such as one whose
  runner crashed or timed out, isn't seen. A claim time after now, or one that isn't a real time,
  is unknown, and only a regular file is an attempt;
- the commit an attempt ran against is where HEAD was when it was claimed, which HEAD's reflog
  records (``HEAD@{<claim time>}``): the commit ``run_next`` took as that slice's ``base_sha``;
- the slice's contract then is its queue entry and the queue's policy in the queue file at that commit.

**Residual risk.** The handoff directory is often ignored by Git, where the scope check doesn't look.
Within a run, the handoff watch fails a runner session that adds there anything a run would read
as a handoff, and renames it so it never counts (``handoff_watch``); a file it couldn't rename is
ignored here for the rest of the run (*untrusted*). Between runs nothing watches the directory, so
a process a runner left behind, or a person, can still forge two well-named, valid ``failed``
attempts of a slice, claimed in the past, and the supervisor refuses that slice. The refusal is
never permanent: any commit outside the queue file and the handoff directory, an edit to the
slice's contract, or ``--allow-repeat-failure`` clears it, and a forged time later than now is ignored.

Anything that can't be read counts as a change, so a slice runs as it did before this check
whenever the evidence is incomplete. The supervisor's own failure reason for an attempt is not
compared: the JSON queue keeps only the status, and the report file is optional and outside the
repository. The reason compared is the status the handoff reported.
"""

from __future__ import annotations

import json
import os
import re
import stat
import subprocess
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Collection, Mapping, Optional, Sequence

from automation.schemas.models import Handoff
from automation.supervisor import policy

# The claim time in a handoff's name, as run_next's timestamp_token writes it.
CLAIM_TIME = re.compile(r"[0-9]{8}T[0-9]{6}Z")
CLAIM_TIME_FORMAT = "%Y%m%dT%H%M%SZ"
OVERRIDE_FLAG = "--allow-repeat-failure"


@dataclass(frozen=True)
class Fingerprint:
    """How an attempt failed: the status its handoff reported, and its failed validations and touched files as sets."""

    status: str
    validations_failed: tuple[str, ...]
    files_touched: tuple[str, ...]


@dataclass(frozen=True)
class Attempt:
    """One attempt at a slice: its handoff's file name, when the slice was claimed, and how it failed.

    ``fingerprint`` is None unless the handoff is valid and reported ``failed``.
    """

    handoff: str
    claimed_at: Optional[datetime]  # None when the name's claim time isn't a real time
    fingerprint: Optional[Fingerprint]


# ---------------------------------------------------------------------------------------------------
# The rules: pure functions of the facts below.
# ---------------------------------------------------------------------------------------------------


def fingerprint(handoff: Any) -> Optional[Fingerprint]:
    """A valid handoff that reported ``failed``, as the failure it records; None for any other.

    Only ``failed`` counts. A ``blocked`` slice waits for a person anyway, and a ``done`` handoff the
    supervisor rejected doesn't say why: its replay, scope and proof results aren't in the handoff.
    """
    if not isinstance(handoff, dict) or not policy.validate_document(handoff, Handoff).is_valid:
        return None
    if handoff["status"] != "failed":
        return None
    return Fingerprint(
        "failed", tuple(sorted(set(handoff["validations_failed"]))), tuple(policy.normalize_paths(handoff["files_touched"]))
    )


def repeated(attempts: Sequence[Attempt], now: datetime) -> Optional[Fingerprint]:
    """The failure the last two of *attempts*, newest first, share, or None when they don't both fail alike.

    Each must have been claimed at a known time no later than *now*. The supervisor names a handoff
    by its clock at the claim, so a later time was written by something else or the clock went back,
    and Git would answer ``HEAD@{<a later time>}`` with HEAD itself: nothing would ever have changed since.
    """
    if len(attempts) < 2:
        return None
    if any(item.claimed_at is None or item.claimed_at > now for item in attempts[:2]):
        return None
    latest, before = attempts[0].fingerprint, attempts[1].fingerprint
    return latest if latest is not None and latest == before else None


def contract(slice_record: Mapping[str, Any], queue_policy: Mapping[str, Any]) -> dict[str, Any]:
    """What a slice is asked to do: its queue entry, apart from its status, and the queue's policy."""
    return {"entry": {key: value for key, value in slice_record.items() if key != "status"}, "policy": dict(queue_policy)}


def outside(paths: Sequence[str], ignored: Sequence[str]) -> list[str]:
    """*paths* that are under none of the *ignored* entries, read as supervisor-owned entries are."""
    prefixes = [policy.owned_entry_prefix(entry) for entry in ignored]
    return sorted({path for path in paths if not any(policy.path_matches_prefix(path, prefix) for prefix in prefixes)})


def changes(
    *,
    contract_now: Mapping[str, Any],
    contract_then: Optional[Mapping[str, Any]],
    changed_paths: Optional[Sequence[str]],
    dirty_paths: Sequence[str],
    ignored: Sequence[str],
) -> list[str]:
    """What changed since the latest attempt was claimed that could change the outcome; empty when nothing did.

    *contract_then* is the slice's contract in the queue file at the commit that attempt ran
    against, None when it couldn't be read. *changed_paths* are the paths the commits since then
    changed, None when Git couldn't list them. *dirty_paths* are the worktree's uncommitted changes
    now. Paths under *ignored* don't count: the queue file, whose status the supervisor writes and
    whose contract is compared instead, and the handoff directory.
    """
    found: list[str] = []
    if contract_then is None:
        found.append("the slice's contract at that commit can't be read")
    else:
        if contract_then["entry"] != contract_now["entry"]:
            found.append("the slice's queue entry")
        if contract_then["policy"] != contract_now["policy"]:
            found.append("the queue's policy")
    if changed_paths is None:
        found.append("Git can't list the commits since")
    else:
        committed = outside(changed_paths, ignored)
        if committed:
            found.append("committed changes to " + ", ".join(committed))
    uncommitted = outside(dirty_paths, ignored)
    if uncommitted:
        found.append("uncommitted changes to " + ", ".join(uncommitted))
    return found


def _listed(values: Sequence[str]) -> str:
    return "[" + ", ".join(values) + "]" if values else "none"


def refusal_message(slice_id: str, attempts: Sequence[Attempt], shared: Fingerprint, base: str) -> str:
    """The ``stop:`` line for a slice whose last two *attempts*, newest first, failed as *shared*."""
    return (
        f"stop: repeated failure: slice {slice_id}'s last two attempts ({attempts[1].handoff}, then "
        f"{attempts[0].handoff}) both reported {shared.status} with the same validations_failed "
        f"{_listed(shared.validations_failed)} and files_touched {_listed(shared.files_touched)}, and nothing that could "
        f"change the outcome has changed since the latest was claimed at commit {base[:12]}: not the slice's queue entry, "
        "not the queue's policy, and no committed or uncommitted change outside the queue file and the handoff directory. "
        "Nothing was claimed and no runner started. Fix the cause and commit it, or change the slice's contract in the "
        "queue. The check doesn't see the agent command, the runner profile or model, the environment, files Git "
        "ignores, installed tools, or a cause that has passed, such as a network outage: when the fix is one of those, "
        f"pass {OVERRIDE_FLAG} to run it anyway."
    )


# ---------------------------------------------------------------------------------------------------
# The readers: the handoff directory and Git.
# ---------------------------------------------------------------------------------------------------


def recent_attempts(handoff_dir: Path, slice_id: str, count: int = 2, untrusted: Collection[str] = ()) -> list[Attempt]:
    """The slice's last *count* attempts, newest first, from the handoffs the supervisor named for it.

    The directory is listed, and only this slice's newest handoffs are read, until *count* are
    found. A file that can't be read or isn't valid JSON is an attempt whose outcome is unknown. A
    valid one that names another slice, whose id makes the same file name, is skipped, and so is
    anything that isn't a regular file, and any name in *untrusted*: files the handoff watch flagged
    and couldn't rename.
    """
    suffix = policy.make_handoff_filename(slice_id, "")
    try:
        names = [entry.name for entry in os.scandir(handoff_dir)]
    except OSError:
        return []
    named = sorted((name for name in names if name.endswith(suffix) and CLAIM_TIME.fullmatch(name[: -len(suffix)])), reverse=True)
    attempts: list[Attempt] = []
    for name in named:
        if name in untrusted or not _regular(handoff_dir / name):
            continue
        try:
            payload = policy.load_json(handoff_dir / name)
        except (OSError, policy.ConfigError, ValueError):
            payload = None
        if isinstance(payload, dict) and isinstance(payload.get("slice_id"), str) and payload["slice_id"] != slice_id:
            continue
        attempts.append(Attempt(name, claim_time(name[: -len(suffix)]), fingerprint(payload)))
        if len(attempts) == count:
            break
    return attempts


def _regular(path: Path) -> bool:
    try:
        return stat.S_ISREG(path.lstat().st_mode)
    except OSError:
        return False


def claim_time(token: str) -> Optional[datetime]:
    """The time a claim token names, in UTC, or None when it isn't a real time, such as month 13."""
    try:
        return datetime.strptime(token, CLAIM_TIME_FORMAT).replace(tzinfo=timezone.utc)
    except ValueError:
        return None


def _git(repo_root: Path, *args: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(["git", *args], cwd=repo_root, capture_output=True, text=True)


def head_at(repo_root: Path, moment: datetime) -> Optional[str]:
    """The commit HEAD was at, at *moment*, from HEAD's reflog; None when the reflog doesn't reach back that far.

    Git warns, and answers with the oldest entry, for a moment before the reflog begins. Any
    warning is taken as no answer.
    """
    stamp = moment.astimezone(timezone.utc).strftime("%Y-%m-%d %H:%M:%S +0000")
    try:
        result = _git(repo_root, "rev-parse", "--verify", f"HEAD@{{{stamp}}}")
    except OSError:
        return None
    sha = result.stdout.strip()
    return sha if result.returncode == 0 and not result.stderr.strip() and sha else None


def contract_at(repo_root: Path, sha: str, queue_relative: str, slice_id: str) -> Optional[dict[str, Any]]:
    """The slice's contract in the queue file at commit *sha*, or None when there is none to read."""
    try:
        result = _git(repo_root, "show", f"{sha}:{queue_relative}")
    except OSError:
        return None
    if result.returncode != 0:
        return None
    try:
        queue_data = json.loads(result.stdout)
    except ValueError:
        return None
    if not isinstance(queue_data, dict) or not isinstance(queue_data.get("policy"), dict):
        return None
    entry = policy.find_slice(queue_data, slice_id) if isinstance(queue_data.get("slices"), list) else None
    return contract(entry, queue_data["policy"]) if isinstance(entry, dict) else None


def changed_since(repo_root: Path, sha: str) -> Optional[list[str]]:
    """The paths that differ between commit *sha* and HEAD, or None when Git can't say."""
    try:
        result = _git(repo_root, "diff", "--name-only", "--relative", "--no-renames", "-z", sha, "HEAD")
    except OSError:
        return None
    if result.returncode != 0:
        return None
    return [policy.normalize_repo_path(path) for path in result.stdout.split("\0") if path.strip()]


def _relative(path: Path, repo_root: Path) -> Optional[str]:
    try:
        return path.resolve().relative_to(repo_root.resolve()).as_posix()
    except ValueError:
        return None


def check(
    *,
    repo_root: Path,
    handoff_dir: Path,
    queue_path: Path,
    slice_record: Mapping[str, Any],
    queue_policy: Mapping[str, Any],
    dirty_paths: Sequence[str],
    now: datetime,
    untrusted: Collection[str] = (),
) -> Optional[str]:
    """The ``stop: repeated failure`` line for the slice about to be claimed, or None to run it.

    Reads the handoff directory's listing and at most the slice's two newest handoffs. Only when
    those two failed alike does it run Git, three times: HEAD's reflog, the queue file at the
    latest attempt's commit, and the diff from that commit to HEAD.
    """
    slice_id = slice_record["slice_id"]
    attempts = recent_attempts(handoff_dir, slice_id, untrusted=untrusted)
    shared = repeated(attempts, now)
    if shared is None:
        return None
    queue_relative = _relative(queue_path, repo_root)
    if queue_relative is None:
        return None  # a queue outside the repository has no history to read its contract from
    claimed_at = attempts[0].claimed_at
    base = None if claimed_at is None else head_at(repo_root, claimed_at)
    if base is None:
        return None
    # Only the supervisor's own records: the queue file, whose contract is compared instead, and the
    # handoffs. Any other supervisor-owned file, such as a Makefile a validation runs, can hold a fix.
    handoff_relative = _relative(handoff_dir, repo_root)
    ignored = [queue_relative, *([handoff_relative] if handoff_relative else [])]
    found = changes(
        contract_now=contract(slice_record, queue_policy),
        contract_then=contract_at(repo_root, base, queue_relative, slice_id),
        changed_paths=changed_since(repo_root, base),
        dirty_paths=dirty_paths,
        ignored=ignored,
    )
    return None if found else refusal_message(slice_id, attempts, shared, base)
