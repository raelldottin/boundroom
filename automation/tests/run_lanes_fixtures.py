"""Shared by the run_lanes tests: a real repository, a scripted agent, and the two supervisors run over it.

The agent is the one unmanaged dependency, so it is a script. Everything else is real: Git, the
queue file, the lane worktrees and the attempt records. Git's global and system configuration are
switched off and every commit's author, committer and date are fixed, so two repositories built
the same way, and the same agent run in each, give the same commit SHAs. That lets the parity tests
compare ``base_sha`` and ``head_sha`` as they are.
"""

from __future__ import annotations

import io
import json
import os
import re
import shlex
import shutil
import subprocess
import sys
from contextlib import redirect_stderr, redirect_stdout
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable, Optional

from automation.supervisor import run_lanes, run_next
from automation.tests import quiet_git

REPO_ROOT = Path(__file__).resolve().parents[2]
QUEUE = "automation/queue/slices.json"
FIXED_DATE = "2026-11-27T00:00:00+00:00"

GIT_ENV = {
    "GIT_CONFIG_GLOBAL": os.devnull,
    "GIT_CONFIG_NOSYSTEM": "1",
    "GIT_AUTHOR_NAME": "t",
    "GIT_AUTHOR_EMAIL": "t@example.invalid",
    "GIT_COMMITTER_NAME": "t",
    "GIT_COMMITTER_EMAIL": "t@example.invalid",
    "GIT_AUTHOR_DATE": FIXED_DATE,
    "GIT_COMMITTER_DATE": FIXED_DATE,
}

# The scripted agent: argv is the handoff file, the slice id, the behaviours file, the queue file,
# the directory it copies the queue into when it starts and, for a repository made for delegation
# (``Repo.delegation``), the context file and the prompt file. Those two are temporary files whose
# names differ between runs, and a timeout's reason quotes the whole command, so the parity tests'
# repositories leave them out. Its working directory is the worktree the supervisor runs it in.
#
# A child lane (SPEC-014 RA-LANE-007) is run with its own slice id, "<parent>.<child>", which the
# queue doesn't have, so the agent reads its record from the context file. A delegating parent's
# revision session is run with the parent's id; the agent tells it by its prompt, and looks up its
# behaviour, and names its snapshots, as "<parent>#revision". A behaviour may be an object,
# {"lane_plan": {...}, "do": "<behaviour>"}, whose handoff then carries that lane plan; "do"
# defaults to "plan", which commits nothing.
AGENT = r"""
import json, os, signal, subprocess, sys, time
from pathlib import Path

handoff, slice_id, behaviours, queue, snapshots = sys.argv[1:6]
context, prompt = (sys.argv[6:8] + [None, None])[:2]  # passed only by a repository made for delegation
# The revision session's prompt ends with this heading (lane_plan.revision_brief); a rename fails the revision tests loudly.
revision = prompt is not None and "## Lane plan revision" in Path(prompt).read_text()
# The manual-proof session's prompt ends with this heading (lane_plan.proof_brief); it is looked up as "<parent>#proofs".
proving = prompt is not None and "## Manual proofs at the final head" in Path(prompt).read_text()
key = slice_id + "#revision" if revision else slice_id + "#proofs" if proving else slice_id
behaviour = json.loads(Path(behaviours).read_text()).get(key, "done")
lane_plan = None
if isinstance(behaviour, dict):
    lane_plan, behaviour = behaviour.get("lane_plan"), behaviour.get("do", "plan")
Path(snapshots).mkdir(parents=True, exist_ok=True)
Path(snapshots, key + ".json").write_text(Path(queue).read_text())
Path(snapshots, key + ".cwd").write_text(os.getcwd())
if prompt is not None:
    Path(snapshots, key + ".prompt").write_text(Path(prompt).read_text())
attempts = Path.cwd().parent / ".attempts" / (Path.cwd().name + ".json")
if attempts.exists():
    Path(snapshots, key + ".record").write_text(attempts.read_text())
setup_marker = Path("setup-ran.marker")
Path(snapshots, key + ".setup").write_text("yes" if setup_marker.exists() else "no")
Path(snapshots, key + ".session").write_text(str(os.getsid(0)))
repository = Path(queue).parents[2]

# Barriers, so a test orders lanes by what happened, never by time: "after:<slice>=<status>;" waits
# until the repository's queue records that status, "await:<file>;" until another agent's snapshot
# file exists. Each gives up after five minutes, so a broken test fails instead of hanging.
def wait_for(ready, what):
    deadline = time.monotonic() + 300
    while not ready():
        if time.monotonic() > deadline:
            sys.exit("the scripted agent gave up waiting for " + what)
        time.sleep(0.02)

def status_of(other):
    try:
        return next(item["status"] for item in json.loads(Path(queue).read_text())["slices"] if item["slice_id"] == other)
    except (OSError, ValueError, StopIteration):
        return None  # read while the supervisor was writing it

# "next:<slice>;" makes the handoff recommend that slice next. "glob:<absolute pattern>;" waits until a
# file matches, such as a child's handoff the supervisor keeps once that child has landed.
# "claim:<a,b>;" makes the handoff claim those validations passed, instead of the record's required ones,
# and "as:<slice>;" makes it name that slice.
recommended = ""
claimed = None
named = slice_id
while behaviour.startswith(("after:", "await:", "next:", "glob:", "claim:", "as:", "forge:")):
    head, _, behaviour = behaviour.partition(";")
    kind, _, what = head.partition(":")
    if kind == "next":
        recommended = what
    elif kind == "claim":
        claimed = [item for item in what.split(",") if item]
    elif kind == "as":
        named = what
    elif kind == "forge":  # forge:<absolute path>; writes a file there, as a runner tampering with evidence would
        Path(what).parent.mkdir(parents=True, exist_ok=True)
        Path(what).write_text(json.dumps({"slice_id": "forged", "summary": "Forged."}))
    elif kind == "after":
        other, _, wanted = what.partition("=")
        wait_for(lambda: status_of(other) == wanted, what)
    elif kind == "glob":
        import glob
        wait_for(lambda: bool(glob.glob(what)), what)
    else:
        wait_for(lambda: Path(snapshots, what).exists(), what)
behaviour = behaviour or "done"

def git(*args):
    subprocess.run(["git", *args], check=True, capture_output=True)

def commit(paths, text="change\n"):
    for path in paths:
        Path(path).parent.mkdir(parents=True, exist_ok=True)
        Path(path).write_text(text)
    git("add", "--", *paths)
    git("commit", "-q", "-m", slice_id)

if behaviour.startswith("exit:"):
    sys.exit(int(behaviour.split(":")[1]))
# These wait to be stopped. One that isn't fails, rather than going on to a done handoff.
if behaviour.startswith("commit-signal:"):  # as signal:, after committing docs/<slice id>.md
    commit(["docs/" + slice_id + ".md"])
    behaviour = "signal:" + behaviour.split(":", 1)[1]
if behaviour.startswith("signal:"):
    os.kill(int(behaviour.split(":")[1]), signal.SIGTERM)
    time.sleep(300)
    sys.exit("the scripted agent was not stopped")
if behaviour.startswith("kill9:"):  # kill9:<file holding the supervisor's pid>
    os.kill(int(Path(behaviour.split(":", 1)[1]).read_text()), signal.SIGKILL)
    time.sleep(300)
    sys.exit("the scripted agent was not stopped")
if behaviour.startswith("kill9-exit:"):  # as kill9, then exits, so nothing holds the dead supervisor's output open
    os.kill(int(Path(behaviour.split(":", 1)[1]).read_text()), signal.SIGKILL)
    sys.exit("the scripted agent killed the supervisor")
if behaviour == "sleep":
    time.sleep(300)
    sys.exit("the scripted agent was not stopped")

record = next((item for item in json.loads(Path(queue).read_text())["slices"] if item["slice_id"] == slice_id), None)
if record is None:  # a child lane, whose record only its context carries
    record = json.loads(Path(context).read_text())["slice"]
# The agent's own file, inside the slice's first allowed directory, so slices with disjoint paths stay disjoint.
first = (record["allowed_paths"] or ["docs/"])[0]
own = (first if first.endswith("/") else "docs/") + slice_id + ".md"
touched = [own]
status = "done"
if behaviour.startswith("work-kill9:"):  # commits its file, leaves a draft uncommitted, then kills the supervisor
    commit([own])
    Path(own + ".draft").write_text("uncommitted draft\n")
    os.kill(int(Path(behaviour.split(":", 1)[1]).read_text()), signal.SIGKILL)
    time.sleep(300)
    sys.exit("the scripted agent was not stopped")
if behaviour == "plan":
    touched = []
elif behaviour in ("done", "commit-handoff", "edit-handoff", "failed", "blocked", "nohandoff"):
    commit([own])
    status = {"failed": "failed", "blocked": "blocked"}.get(behaviour, "done")
elif behaviour == "outside":
    touched = [own, "src/outside.md"]
    commit(touched)
elif behaviour == "whitespace":
    commit([own], "trailing   \n")
elif behaviour == "toomany":
    touched = [own, "docs/two.md", "docs/three.md"]
    commit(touched)
elif behaviour == "uncommitted":
    Path(own).parent.mkdir(parents=True, exist_ok=True)
    Path(own).write_text("left behind\n")
elif behaviour == "next-other":
    commit([own])
elif behaviour == "move-main":
    commit([own])
    subprocess.run(["git", "-C", str(repository), "commit", "-q", "--allow-empty", "-m", "moved"], check=True)
elif behaviour == "switch-branch":
    commit([own])
    subprocess.run(["git", "-C", str(repository), "checkout", "-q", "-b", "elsewhere"], check=True)
elif behaviour.startswith("shared:"):  # shared:<path>, commits a supervisor-owned file beside its own
    shared = behaviour.split(":", 1)[1]  # which the handoff doesn't list as touched
    Path(shared).parent.mkdir(parents=True, exist_ok=True)
    Path(shared).write_text(slice_id + " was here\n")
    Path(own).parent.mkdir(parents=True, exist_ok=True)
    Path(own).write_text("change\n")
    git("add", "-f", "--", own, shared)
    git("commit", "-q", "-m", slice_id)
elif behaviour == "conflict-main":
    commit([own])
    # Someone commits the same file to the repository's branch, differently, while the lane runs.
    Path(repository, own).parent.mkdir(parents=True, exist_ok=True)
    Path(repository, own).write_text("committed on the branch meanwhile\n")
    subprocess.run(["git", "-C", str(repository), "add", "--", own], check=True)
    subprocess.run(["git", "-C", str(repository), "commit", "-q", "-m", "meanwhile"], check=True)
elif behaviour == "block-ff":
    commit([own])
    Path(repository, own).write_text("an untracked file the fast-forward would overwrite\n")
elif behaviour.startswith("push:"):  # push:<remote>, after committing: tries to publish the work two ways
    commit([own])
    remote = behaviour.split(":", 1)[1]
    tried = [subprocess.run(["git", "push", *args], capture_output=True, text=True) for args in ([], [remote, "HEAD:refs/heads/pushed"])]
    Path(snapshots, key + ".push").write_text(json.dumps([[done.returncode, done.stderr] for done in tried]))
elif behaviour == "edit-queue":  # commits its own file, then widens its own entry in its worktree's queue, uncommitted
    commit([own])
    edited = json.loads(Path("automation/queue/slices.json").read_text())
    next(item for item in edited["slices"] if item["slice_id"] == slice_id)["allowed_paths"].append("README.md")
    Path("automation/queue/slices.json").write_text(json.dumps(edited, indent=2) + "\n")
elif behaviour.startswith("queue:"):
    # Commits its own file, then edits the repository's queue by its absolute path, as a person might while the
    # slice runs: queue:add, queue:notes:<id>, queue:status:<id>=<status>, queue:policy, queue:own (its own entry).
    commit([own])
    edited = json.loads(Path(queue).read_text())
    op, _, arg = behaviour.split(":", 1)[1].partition(":")
    entries = {item["slice_id"]: item for item in edited["slices"]}
    if op == "add":  # a copy of the running slice's entry, or the queue's first for a child lane, which has none
        template = entries.get(slice_id) or edited["slices"][0]
        added = dict(template, slice_id="added-by-person", status="queued", depends_on=[], priority=0)
        edited["slices"].append(added | {"allowed_paths": ["docs/added/"]})  # disjoint, so nothing holds it back
    elif op == "notes":
        entries[arg]["notes"] = "edited by a person"
    elif op == "status":
        other, _, wanted = arg.partition("=")
        entries[other]["status"] = wanted
    elif op == "policy":
        edited["policy"]["supervisor_owned_paths"] = ["automation/handoffs/"]
    elif op == "own":
        entries[slice_id]["max_files_changed"] += 5
    elif op in ("entry", "entry-exit"):  # another slice's entry; entry-exit then exits 3, so no verdict is judged
        entries[arg]["max_files_changed"] += 5
    Path(queue).write_text(json.dumps(edited, indent=2) + "\n")
    if op == "entry-exit":
        sys.exit(3)
elif behaviour.startswith("proofs:"):  # proofs:<type,...>: makes each manual proof at HEAD, commits nothing
    import hashlib
    touched = []
    head_sha = subprocess.run(["git", "rev-parse", "HEAD"], check=True, capture_output=True, text=True).stdout.strip()
    provided = []
    for proof_type in behaviour.split(":", 1)[1].split(","):
        proof = Path("automation/proofs", slice_id, proof_type + ".txt")
        proof.parent.mkdir(parents=True, exist_ok=True)
        proof.write_text("proof of " + proof_type + " at " + head_sha + "\n")
        provided.append({"proof_type": proof_type, "slice_id": slice_id, "commit_sha": head_sha, "path": str(proof),
                         "created_at": "2026-11-27T00:00:00Z", "sha256": hashlib.sha256(proof.read_bytes()).hexdigest()})
elif behaviour == "reset-one":  # throws away the commit HEAD is at, then hands over no plan
    touched = []
    git("reset", "-q", "--hard", "HEAD~1")
elif behaviour.startswith("symlink:"):  # symlink:<path>=<target>, committed as a symbolic link
    link, _, target = behaviour.split(":", 1)[1].partition("=")
    Path(link).parent.mkdir(parents=True, exist_ok=True)
    os.symlink(target, link)
    touched = [link]
    git("add", "--", link)
    git("commit", "-q", "-m", slice_id)
if behaviour == "nohandoff":
    sys.exit(0)
recommended = "someone-else" if behaviour == "next-other" else recommended
written = {
    "slice_id": named, "status": status, "summary": "Scripted.", "files_touched": touched,
    "validations_passed": record["required_validations"] if claimed is None else claimed,
    "validations_failed": [], "proof_level": "doc-only",
    "missing_proof_levels": [], "contract_status_changes": [], "residual_risks": ["None known."],
    "recommended_next_slice": recommended, "recommended_next_reason": "", "repo_clean_status": "clean",
    "git_mirror_status": "not-checked", "dirty_paths_outside_scope": [], "timestamp": "2026-11-27T00:00:00Z"}
if lane_plan is not None:
    written["lane_plan"] = lane_plan
if behaviour.startswith("proofs:"):
    written["provided_proofs"] = provided
    written["verified_commit_sha"] = head_sha
Path(handoff).parent.mkdir(parents=True, exist_ok=True)
Path(handoff).write_text(json.dumps(written))
if behaviour in ("commit-handoff", "edit-handoff"):
    git("add", "-f", "--", handoff)
    git("commit", "-q", "-m", slice_id + " handoff")
if behaviour == "edit-handoff":
    edited = json.loads(Path(handoff).read_text())
    edited["summary"] = "Edited after the commit."
    Path(handoff).write_text(json.dumps(edited))
"""


def slice_record(slice_id: str, priority: int, **fields: Any) -> dict:
    record = {
        "slice_id": slice_id,
        "title": slice_id,
        "status": "queued",
        "priority": priority,
        "domain": "example",
        "allowed_paths": ["docs/"],
        "required_validations": [],
        "depends_on": [],
        "max_files_changed": 1,
        "notes": "",
    }
    return record | fields


def queue_document(slices: list[dict], **policy_fields: Any) -> dict:
    return {
        "version": 1,
        "policy": {
            "consecutive_autonomous_limit": 5,
            "handoff_timeout_seconds": 60,
            "agent_command_template": "",
            "supervisor_owned_paths": [QUEUE, "automation/handoffs/"],
        }
        | policy_fields,
        "slices": slices,
    }


def git(repo: Path, *args: str) -> str:
    return subprocess.run(["git", "-C", str(repo), *args], check=True, capture_output=True, text=True).stdout.strip()


def isolate_environment(monkeypatch: Any, state: Path) -> None:
    """No inherited Boundroom, telemetry or Git setting; fixed commit identity and dates; a canonical state directory."""
    for name in list(os.environ):
        if name.startswith(("BOUNDROOM_", "REPO_AUTOMATION_", "OWLORY_", "OTEL_", "GIT_")):
            monkeypatch.delenv(name)
    for name, value in GIT_ENV.items():
        monkeypatch.setenv(name, value)
    # Removing every GIT_ variable also removed the suite's quiet-git settings; put them back.
    quiet: dict[str, str] = {}
    quiet_git.quiet(quiet)
    for name, value in quiet.items():
        monkeypatch.setenv(name, value)
    state.mkdir(parents=True, exist_ok=True)
    monkeypatch.setenv("XDG_STATE_HOME", str(state.resolve()))


@dataclass
class Repo:
    """One repository for one supervisor run, and where its agent leaves what it saw."""

    root: Path
    work: Path  # the agent script, its behaviours and its snapshots live here, outside the repository
    delegation: bool = False  # the agent command also passes the context and prompt files (RA-LANE-007)

    @property
    def queue(self) -> Path:
        return self.root / QUEUE

    @property
    def snapshots(self) -> Path:
        return self.work / "snapshots"

    def statuses(self) -> dict[str, str]:
        return {item["slice_id"]: item["status"] for item in json.loads(self.queue.read_text(encoding="utf-8"))["slices"]}

    def head(self) -> str:
        return git(self.root, "rev-parse", "HEAD")

    def agent_command(self) -> str:
        return " ".join(
            [
                shlex.quote(sys.executable),
                shlex.quote(str(self.work / "agent.py")),
                "{handoff_file}",
                "{slice_id}",
                shlex.quote(str(self.work / "behaviours.json")),
                shlex.quote(str(self.queue)),
                shlex.quote(str(self.snapshots)),
                *(["{context_file}", "{prompt_file}"] if self.delegation else []),
            ]
        )

    def behave(self, behaviours: dict[str, Any]) -> None:
        (self.work / "behaviours.json").write_text(json.dumps(behaviours), encoding="utf-8")


def make_repo(base: Path, document: dict, *, ignore_handoffs: bool = True, extra_files: Optional[dict[str, str]] = None) -> Repo:
    """A committed repository holding the queue and the prompt fragments, as a consumer's sync leaves them."""
    root = (base / "repo").resolve()
    work = (base / "work").resolve()
    root.mkdir(parents=True)
    work.mkdir(parents=True)
    (work / "agent.py").write_text(AGENT, encoding="utf-8")
    shutil.copytree(REPO_ROOT / "automation/prompts", root / "automation/prompts")
    ignored = ["automation/handoffs/"] if ignore_handoffs else []
    (root / ".gitignore").write_text("".join(f"{line}\n" for line in [*ignored, "*.marker"]), encoding="utf-8")
    (root / "docs").mkdir()
    (root / "docs/README.md").write_text("docs\n", encoding="utf-8")
    for relative, text in (extra_files or {}).items():
        (root / relative).parent.mkdir(parents=True, exist_ok=True)
        (root / relative).write_text(text, encoding="utf-8")
    repo = Repo(root, work)
    repo.queue.parent.mkdir(parents=True)
    repo.queue.write_text(json.dumps(document, indent=2) + "\n", encoding="utf-8")
    repo.behave({})
    git(root, "init", "-q", "-b", "main")
    git(root, "add", "-A")
    git(root, "commit", "-q", "-m", "init")
    return repo


def split_printed(stdout: str) -> tuple[list[dict], list[str]]:
    """The reports a run printed, as JSON, and every other line it printed."""
    decoder = json.JSONDecoder()
    reports: list[dict] = []
    others: list[str] = []
    position = 0
    while position < len(stdout):
        end = stdout.find("\n", position)
        end = len(stdout) if end < 0 else end
        if stdout.startswith("{", position):
            report, position = decoder.raw_decode(stdout, position)
            reports.append(report)
            continue
        line = stdout[position:end]
        if line.strip():
            others.append(line)
        position = end + 1
    return reports, others


@dataclass
class Outcome:
    exit_code: int
    stdout: str
    stderr: str
    reports: list[dict]
    queue_text: str
    snapshots: dict[str, str]
    head: str


def run(entry: Callable[..., int], module: Any, repo: Repo, flags: list[str], monkeypatch: Any) -> Outcome:
    """Run one supervisor's command-line entry over *repo*, as a person would, and collect what it left."""
    report_file = repo.work / "reports.jsonl"
    report_file.unlink(missing_ok=True)
    monkeypatch.setattr(module, "REPO_ROOT", repo.root)
    out, err = io.StringIO(), io.StringIO()
    argv = ["--queue", QUEUE, "--agent-cmd", repo.agent_command(), "--report-file", str(report_file), *flags]
    with redirect_stdout(out), redirect_stderr(err):
        code = entry(argv)
    reports = [json.loads(line) for line in report_file.read_text(encoding="utf-8").splitlines()] if report_file.exists() else []
    snapshots = (
        {path.name: path.read_text(encoding="utf-8") for path in sorted(repo.snapshots.glob("*.json"))}
        if repo.snapshots.exists()
        else {}
    )
    return Outcome(code, out.getvalue(), err.getvalue(), reports, repo.queue.read_text(encoding="utf-8"), snapshots, repo.head())


def is_ancestor(repo: Repo, commit: str, ref: str = "HEAD") -> bool:
    return subprocess.run(["git", "-C", str(repo.root), "merge-base", "--is-ancestor", commit, ref], check=False).returncode == 0


def group_alive(session_file: Path) -> bool:
    try:
        os.killpg(int(session_file.read_text(encoding="utf-8")), 0)
    except ProcessLookupError:
        return False
    return True


def controller_pid(repo: Repo) -> Path:
    """Where a process run of ``run_lanes`` writes its pid, for an agent or a validation to kill it."""
    return repo.work / "controller.pid"


def run_lanes_in_a_process(repo: Repo, flags: list[str]) -> subprocess.CompletedProcess[str]:
    """``run_lanes`` in a process of its own, which a test may kill as ``kill -9`` would.

    Its output goes to files, not pipes, and only the controller is waited for. A killed
    controller's runners outlive it and keep its output open, so reading pipes to their end
    would wait for them, as long as a sleeping runner sleeps, though the controller is long gone.
    """
    argv = ["--queue", QUEUE, "--agent-cmd", repo.agent_command(), *flags]
    code = (
        "import os, sys\nfrom pathlib import Path\nfrom automation.supervisor import run_lanes\n"
        f"Path({str(controller_pid(repo))!r}).write_text(str(os.getpid()))\n"
        f"sys.exit(run_lanes.main({argv!r}, repo_root=Path({str(repo.root)!r})))\n"
    )
    out_path, err_path = repo.work / "controller.out", repo.work / "controller.err"
    command = [sys.executable, "-c", code]
    with out_path.open("w", encoding="utf-8") as out, err_path.open("w", encoding="utf-8") as err:
        process = subprocess.Popen(command, cwd=REPO_ROOT, env=dict(os.environ), stdout=out, stderr=err, text=True)
        try:
            returncode = process.wait(timeout=600)
        except subprocess.TimeoutExpired:
            process.kill()
            raise
    return subprocess.CompletedProcess(
        command, returncode, out_path.read_text(encoding="utf-8"), err_path.read_text(encoding="utf-8")
    )


class Crash(BaseException):
    """A crash nothing in the supervisor catches, as a power cut or kill -9 would leave it."""


def run_next_over(repo: Repo, flags: list[str], monkeypatch: Any) -> Outcome:
    return run(run_next._cli_entry, run_next, repo, flags, monkeypatch)


def run_lanes_over(repo: Repo, flags: list[str], monkeypatch: Any) -> Outcome:
    return run(run_lanes._cli_entry, run_lanes, repo, flags, monkeypatch)


class _FixedClock(datetime):
    @classmethod
    def now(cls, tz: Any = None) -> _FixedClock:  # run_next asks for UTC, and the fixed time is UTC
        return cls(2026, 11, 27, 12, 0, 0, tzinfo=timezone.utc)


def freeze_run_next_clock(monkeypatch: Any) -> None:
    """Fix the clock run_next names handoffs by, so two runs name them alike and commit identical trees."""
    monkeypatch.setattr(run_next, "datetime", _FixedClock)


def lane_root(state: Path) -> Path:
    """The one lane root under *state*: the repository id is a hash, so it is found, not computed."""
    roots = list((state / "boundroom" / "lanes").iterdir())
    assert len(roots) == 1, roots
    return roots[0]


def normalize(value: Any, repositories: list[Path], lane_roots: list[Path], *, drop: tuple[str, ...] = ("lane",)) -> Any:
    """*value* with the worktree a slice ran in replaced by ``<worktree>``, and the *drop* keys left out.

    These are the fields SPEC-014 invariant 6 allows to differ: the worktree, so the handoff path
    under it, and the report's ``lane`` block that names it. The clock readings in a report's
    ``slice_run`` are replaced too, as they differ between two runs of run_next itself. A lane worktree is its lane root and
    attempt id; run_next's is the repository. *repositories* also holds each run's agent directory,
    which the test's agent command names.
    """
    patterns = [re.compile(re.escape(str(root)) + r"/[A-Za-z0-9][A-Za-z0-9._-]*") for root in lane_roots]
    patterns += [re.compile(re.escape(str(path))) for path in sorted(repositories, key=lambda path: -len(str(path)))]
    return _replace(value, patterns, drop)


def _timeless(slice_run: Any) -> Any:
    """A report's ``slice_run`` with its clock readings replaced: two runs of run_next itself differ there.

    Whether a runner ran, its exit code and what it reported are kept, so they are compared.
    """
    if not isinstance(slice_run, dict):
        return slice_run
    timeless = {**slice_run, **{key: "<time>" for key in ("started_at", "finished_at", "duration_seconds") if key in slice_run}}
    if isinstance(slice_run.get("runner"), dict):
        timeless["runner"] = {**slice_run["runner"], "seconds": "<time>"}
    return timeless


def _replace(value: Any, patterns: list[re.Pattern[str]], drop: tuple[str, ...]) -> Any:
    if isinstance(value, dict):
        return {
            key: _replace(_timeless(item) if key == "slice_run" else item, patterns, drop)
            for key, item in value.items()
            if key not in drop
        }
    if isinstance(value, list):
        return [_replace(item, patterns, drop) for item in value]
    if isinstance(value, str):
        for pattern in patterns:
            value = pattern.sub("<worktree>", value)
        # subprocess reports the time left on its timer, such as 4.99991 or 5, so two runs of
        # run_next itself differ here. This is the one normalized field that doesn't name a worktree.
        return TIMED_OUT.sub(r"\1<seconds> seconds", value)
    return value


TIMED_OUT = re.compile(r"(timed out after )[0-9.]+ seconds?")
