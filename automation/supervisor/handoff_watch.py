"""Nothing but the supervisor may add what a later run reads as a handoff (``handoff_dir_tampered``).

The handoffs in the repository's handoff directory are evidence later runs read: the repeated-failure
check counts a slice's attempts from them (``repeat_failure``), and the context bundle quotes a
slice's previous handoff (``policy.HandoffIndex``). The directory is often ignored by Git, so the
scope check never sees what a runner writes there, and a runner could plant attempts of another slice.

**What is watched.** The supervisor lists the handoff directories around every runner session, in
``run_next.agent_steps``: a slice's runner, and under ``run_lanes`` a child lane's and a delegating
parent's revision and manual-proof sessions. A *window* is one session. It watches the repository's
handoff directory, which every session shares, and the directory the session's own handoff goes in
when that is another one, such as a lane worktree's or a child lane's, which is the session's own.
``between`` looks at the shared directory again before the next slice's checks, so a file written
after a session ended, such as by a process its runner left behind, is found too.

**What is flagged.** Only what a later run would read as a handoff: an entry whose name ends in
``.json`` (hidden names included: pathlib's ``glob("*.json")`` matches them from Python 3.12) and
that isn't a directory, that is new or whose contents changed, and that is named as the supervisor
names an attempt or its ``.recovered.json`` copy (the names ``policy.HandoffIndex.latest_attempt``
reads), is a symbolic link, or holds a JSON object with a string ``slice_id``. A
``.DS_Store``, an editor's temporary file or dangling ``.#<name>`` lock link to ``user@host.pid``
(looked at again every time, so a target created later is flagged), a ``Makefile`` or a
``package.json`` is left alone. An entry whose inode, size, modification time and change time are
unchanged is unchanged. When any of them moved, its contents decide, against a hash taken when the
run first listed the directory: a touch, a hard link or an extended attribute moves the times and
changes nothing, while a same-size rewrite with its mtime put back moves the change time, which
can't be set back, and is compared.

**What happens.** Each flagged file is renamed to ``<name>.rejected-<label>``, kept as evidence,
never deleted, and never read as a handoff, and the session fails with ``handoff_dir_tampered``. A
file the supervisor can't rename fails the session the same way, names the file for a person to
remove, and is ignored for the rest of the run (``untrusted``). So does a watched directory that
can't be listed, such as one a runner made unreadable: its baseline is kept, so when it can be
listed again only what is new counts. After either, every later look (``between``) stops: the run,
under ``run_lanes`` too, starts no more sessions. A failure stops the run.

**Who fails.** A file in a session's own directory fails that session only, whoever wrote it: it is
attributed to the directory's owner. A file in the shared directory fails every session whose window
was open when it was found, since which of them wrote it can't be told, and the failure says so.

**The supervisor's own writes** are recorded with ``recorded`` so no window flags them: handoffs it
carries or keeps, ``.plan-N.json`` copies, and the ``--report-file`` after each report.

**Limits.**

- The watch sees one run. A file written between two runs, by a process a runner left behind, a
  person or a tool, is the next run's starting point and isn't flagged.
- A removed file isn't counted: removing evidence adds none.
- A symbolic link is judged by itself, not by its target. A link the run first saw is not looked at
  again when only its target changes, unless it is an editor's lock link.
- With a ``--handoff-dir`` outside the repository, every lane's runner writes its handoff into the
  shared directory. A runner that writes it under a temporary ``.json`` name and then renames it
  can be caught mid-write by another lane's session ending: the temporary file is flagged, and every
  session running then fails.
- A validation the supervisor replays, or any other command it runs, that writes a ``.json``
  holding a ``slice_id`` into the shared directory is flagged like a runner's write.

**Cost.** One listing (``scandir`` and ``lstat``) of the shared directory when each session ends
and before each slice's checks, and of a session's own directory when it ends; a directory is
listed at a session's start only the first time the run sees it. Each listing grows with every entry
in the directory, the ``.rejected-*`` files that accumulate there included. The first listing in a
run also hashes every ``.json`` file there; later ones read only files whose metadata moved.
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import stat
from dataclasses import dataclass, field
from pathlib import Path
from typing import Optional

from automation.supervisor import policy

TAMPERED = "handoff_dir_tampered"
# The names an attempt's handoff is read by (``policy.HandoffIndex.latest_attempt``, ``repeat_failure``): the
# supervisor's name for it (``policy.make_handoff_filename``), or that name's ``.recovered.json`` copy.
# ``make_handoff_filename`` keeps every character ``str.isalnum`` accepts, which ``\w`` matches, so
# ``<token>-café.json`` is an attempt's name too; a ``.plan-N.json`` copy is not.
ATTEMPT_NAME = re.compile(policy.HANDOFF_TOKEN_PATTERN + r"-[\w-]+(?:\.recovered)?\.json")
SUFFIX = ".json"


@dataclass(frozen=True)
class Entry:
    """One ``.json`` entry as last seen: its inode, size and modification time, whether it is a link, and its hash."""

    inode: int
    size: int
    mtime_ns: int
    # The change time can't be set back, so a rewrite that restores the size and mtime still moves it.
    # It only triggers the comparison: a touch, a hard link or an extended attribute moves it too, and
    # the hash then finds the contents unchanged.
    ctime_ns: int
    link: bool
    digest: Optional[str]

    def same_metadata(self, other: Entry) -> bool:
        return (self.inode, self.size, self.mtime_ns, self.ctime_ns, self.link) == (
            other.inode,
            other.size,
            other.mtime_ns,
            other.ctime_ns,
            other.link,
        )


def _resolved(path: Path) -> Path:
    try:
        return path.resolve()
    except OSError:
        return path.absolute()


def _digest(path: Path) -> Optional[str]:
    try:
        return hashlib.sha256(path.read_bytes()).hexdigest()
    except OSError:
        return None


def _entry(path: Path, *, digest: bool) -> Optional[Entry]:
    """*path* as an ``Entry``, or None when it is gone or a directory. A link's digest is None: it isn't read."""
    try:
        found = path.lstat()
    except OSError:
        return None
    if stat.S_ISDIR(found.st_mode):
        return None
    link = stat.S_ISLNK(found.st_mode)
    regular = stat.S_ISREG(found.st_mode)
    return Entry(
        found.st_ino, found.st_size, found.st_mtime_ns, found.st_ctime_ns, link, _digest(path) if digest and regular else None
    )


def listing(directory: Path, *, digests: bool = False) -> Optional[dict[str, Entry]]:
    """Every ``.json`` entry of *directory* but its directories; empty when it doesn't exist, None when it can't be listed."""
    try:
        # Hidden names too: pathlib's glob("*.json") matches them from Python 3.12, so HandoffIndex reads them.
        names = [entry.name for entry in os.scandir(directory) if entry.name.endswith(SUFFIX)]
    except FileNotFoundError:
        return {}  # gone, or not made yet: no evidence in it
    except OSError:
        return None
    found: dict[str, Entry] = {}
    for name in names:
        entry = _entry(directory / name, digest=digests)
        if entry is not None:
            found[name] = entry
    return found


def readable_as_handoff(path: Path, entry: Entry) -> bool:
    """Whether a later run could read *path* as a handoff: named as an attempt, a link, or holding a ``slice_id``."""
    if entry.link:
        # An editor's lock, such as Emacs's dangling .#<name> link, reads as nothing; any other link is never the supervisor's.
        return not lock_link(path)
    if ATTEMPT_NAME.fullmatch(path.name):
        return True
    try:
        payload = json.loads(path.read_bytes())
    except (OSError, ValueError):
        return False
    return isinstance(payload, dict) and isinstance(payload.get("slice_id"), str)


def lock_link(path: Path) -> bool:
    """Whether *path* is an editor's lock: a dangling ``.#<name>`` link to ``user@host.pid``, with no ``/`` in its target.

    It reads as nothing while it dangles. Its target is a name in the same directory, which something
    could create later, so the watch looks at a lock link again every time, whatever its metadata.
    """
    try:
        target = os.readlink(path)
    except OSError:
        return False
    return path.name.startswith(".#") and "/" not in target and "@" in target and not path.exists()


def _same_file(path: Path, expected: Path) -> bool:
    """Whether *path* is *expected*: by name, or on a case-insensitive file system, by its other letter case."""
    if path == expected:
        return True
    if path.parent != expected.parent or path.name.casefold() != expected.name.casefold():
        return False
    try:
        return os.path.samefile(path, expected)
    except OSError:
        return False


class HandoffDirTampered(Exception):
    """A session's runner, or one beside it, added to a handoff directory what a later run would read as a handoff.

    ``exit_code`` is the runner's, None when it never exited, as at its timeout.
    """

    def __init__(self, message: str, exit_code: Optional[int] = None) -> None:
        super().__init__(message)
        self.exit_code = exit_code

    def with_exit(self, exit_code: Optional[int]) -> HandoffDirTampered:
        return HandoffDirTampered(str(self), exit_code)


@dataclass
class Finding:
    """What one look at a directory found: files renamed, and files that couldn't be."""

    renamed: list[Path] = field(default_factory=list)
    stuck: list[Path] = field(default_factory=list)
    unlisted: list[Path] = field(default_factory=list)

    def __bool__(self) -> bool:
        return bool(self.renamed or self.stuck or self.unlisted)

    def describe(self) -> str:
        parts = []
        if self.renamed:
            parts.append(
                "Renamed, kept as evidence and never read as a handoff: " + ", ".join(str(path) for path in self.renamed) + "."
            )
        if self.stuck:
            parts.append(
                "These couldn't be renamed, so this run starts nothing more and ignores them; a person must look at and "
                "remove each before the next run: " + ", ".join(str(path) for path in self.stuck) + "."
            )
        if self.unlisted:
            parts.append(
                "These handoff directories couldn't be listed, so what was added there can't be told, and this run "
                "starts nothing more; a person must restore their permissions and look at what is in them before the "
                "next run: " + ", ".join(str(path) for path in self.unlisted) + "."
            )
        return " ".join(parts)


@dataclass
class Event:
    """A file found in the shared directory, and the sessions that were running then."""

    finding: Finding
    sessions: tuple[str, ...]


@dataclass(eq=False)
class Window:
    """One runner session: who it is, its own directories, its own handoff, and the shared findings made while it ran."""

    who: str
    private: tuple[Path, ...]
    expected: Path
    label: str
    events: list[Event] = field(default_factory=list)


@dataclass
class HandoffWatch:
    """The handoff directories of one supervised run, as the supervisor last saw them."""

    shared: Path
    baselines: dict[Path, dict[str, Entry]] = field(default_factory=dict)
    open: list[Window] = field(default_factory=list)
    stuck: set[Path] = field(default_factory=set)
    last: tuple[str, ...] = ()  # the sessions that ended since the previous ``between``

    def __post_init__(self) -> None:
        self.shared = _resolved(self.shared)

    def untrusted(self) -> set[str]:
        """The names in the shared directory of files the watch flagged and couldn't rename: no run may read them."""
        return {path.name for path in self.stuck if path.parent == self.shared}

    def _baseline(self, directory: Path) -> dict[str, Entry]:
        if directory not in self.baselines:
            found = listing(directory, digests=True)
            if found is None:
                self.stuck.add(directory)  # fail closed: a directory the run can't watch stops it
            self.baselines[directory] = found or {}
        return self.baselines[directory]

    def begin(self, *private: Path, expected: Path, who: str) -> Window:
        """Open a window for *who*'s session, whose own handoff is *expected*, with its own directories *private*.

        A directory already seen in this run keeps the baseline it has: what another session wrote
        there since is still that session's to answer for, not part of this one's starting point.
        """
        self._baseline(self.shared)
        own = tuple(dict.fromkeys(_resolved(path) for path in private if _resolved(path) != self.shared))
        for directory in own:
            self._baseline(directory)
        expected = _resolved(expected.parent) / expected.name
        window = Window(who, own, expected, expected.stem)
        self.open.append(window)
        return window

    def recorded(self, path: Optional[Path]) -> None:
        """The supervisor wrote *path*: no window flags it as it is now. None is a copy that wasn't made."""
        if path is None:
            return
        path = _resolved(path.parent) / path.name
        baseline = self.baselines.get(path.parent)
        if baseline is None or not path.name.endswith(SUFFIX):
            return
        entry = _entry(path, digest=True)
        if entry is None:
            baseline.pop(path.name, None)
        else:
            baseline[path.name] = entry

    def end(self, window: Window) -> Optional[HandoffDirTampered]:
        """Close *window*: rename what its session or one beside it added, and return its failure, or None."""
        if window not in self.open:
            return None
        own = Finding()
        for directory in window.private:
            self._look(directory, [window.expected], window.label, own)
        shared = self._look_shared(window.label)
        if shared:
            self._record_event(shared)
        self.open.remove(window)
        self.last = (*self.last, window.who)
        return failure(window, own)

    def between(self, *, claimed: bool = False) -> Optional[str]:
        """Look at the shared directory before the next slice's checks; the ``stop:`` line for what appeared, or None.

        What appeared after the sessions that ended since the last look, while no window of theirs
        was open, is theirs: a process a runner left behind can still write. Sessions still running
        fail for it too. *claimed* is a check inside a claimed slice, before one of its lane sessions.
        """
        first = self.shared not in self.baselines
        self._baseline(self.shared)
        ended, self.last = self.last, ()
        found = Finding() if first else self._look_shared("between-sessions")
        outcome = "The session that would have read them didn't start. " if claimed else "Nothing was claimed. "
        if found:
            if self.open:
                self._record_event(found)
            sessions = ", ".join((*ended, *(item.who for item in self.open))) or "no session of this run"
            return (
                f"stop: files that a later run would read as handoffs appeared in the repository's handoff directory "
                f"{self.shared} after a runner session ended, and only the supervisor writes there. They may come from a "
                f"process a runner left behind, or a person or a tool editing the directory; the sessions that ran since "
                f"the last look: {sessions}. " + outcome + found.describe()
            )
        if self.stuck:
            # Once something couldn't be renamed or listed, this run starts nothing more, under run_lanes too.
            return (
                "stop: the handoff watch found earlier in this run what it couldn't rename or list, so this run "
                "starts nothing more: "
                + ", ".join(str(path) for path in sorted(self.stuck))
                + ". "
                + outcome
                + "A person must look at and remove or restore each before the next run."
            )
        return None

    def _record_event(self, found: Finding) -> None:
        event = Event(found, tuple(item.who for item in self.open))
        for item in self.open:
            item.events.append(event)

    def _look_shared(self, label: str) -> Finding:
        found = Finding()
        self._look(self.shared, [item.expected for item in self.open], label, found)
        return found

    def _look(self, directory: Path, expected: list[Path], label: str, found: Finding) -> None:
        baseline = self._baseline(directory)
        now = listing(directory)
        if now is None:
            # Fail closed, and keep the baseline: when the directory can be listed again, only what is new counts.
            if directory not in self.stuck:
                self.stuck.add(directory)
                found.unlisted.append(directory)
            return
        for name in set(baseline) - set(now):
            del baseline[name]  # removed: no evidence added
        for name in sorted(now):
            entry, before = now[name], baseline.get(name)
            path = directory / name
            if path in self.stuck:
                continue
            if before is not None and before.same_metadata(entry) and not (entry.link and path.name.startswith(".#")):
                continue  # a lock link is looked at again: its target may have been created since
            entry = Entry(
                entry.inode, entry.size, entry.mtime_ns, entry.ctime_ns, entry.link, None if entry.link else _digest(path)
            )
            if before is not None and not entry.link and before.digest is not None and before.digest == entry.digest:
                baseline[name] = entry  # only its times changed
                continue
            if any(_same_file(path, item) for item in expected) or not readable_as_handoff(path, entry):
                baseline[name] = entry
                continue
            self._reject(path, label, baseline, found)

    def _reject(self, path: Path, label: str, baseline: dict[str, Entry], found: Finding) -> None:
        target = path.with_name(f"{path.name}.rejected-{label}")
        number = 1
        while target.exists() or target.is_symlink():
            number += 1
            target = path.with_name(f"{path.name}.rejected-{label}-{number}")
        try:
            os.rename(path, target)
        except OSError:
            self.stuck.add(path)  # fail closed: never read, never counted again, named for a person
            baseline.pop(path.name, None)
            found.stuck.append(path)
            return
        baseline.pop(path.name, None)
        found.renamed.append(target)


def failure(window: Window, own: Finding) -> Optional[HandoffDirTampered]:
    """*window*'s failure: a file in its own directory, or in the shared one while it ran; None when neither."""
    parts = []
    if own:
        parts.append(
            f"A file a later run would read as a handoff appeared in its own handoff directory while the runner of "
            f"{window.who} ran, beside its handoff, and only the supervisor writes there. " + own.describe()
        )
    for event in window.events:
        parts.append(
            "A file a later run would read as a handoff appeared in the repository's handoff directory while these "
            "runner sessions ran: " + ", ".join(event.sessions) + ". Which of them wrote it can't be told, so the work of "
            "none of them is trusted. " + event.finding.describe()
        )
    return HandoffDirTampered(" ".join(parts)) if parts else None
