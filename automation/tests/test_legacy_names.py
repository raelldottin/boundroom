"""The names v0.7.0 removed are never read, and one still set is refused, not ignored (SPEC-009 RA-ENT-002).

The `REPO_AUTOMATION_*` names from before 0.3.0 and `OWLORY_CODEX_BIN` chose the runner, an
executable or a permission mode. Silently ignoring one would run a different runner, binary or mode
than the operator asked for, so a run that finds one set, with its `BOUNDROOM_*` name unset, stops
with exit 78 before it claims anything. Beside its new name it was already ignored, so it only warns.
"""

from __future__ import annotations

import io
import json
import os
import re
import subprocess
import tempfile
import unittest
import unittest.mock
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path

from automation.supervisor import run_lanes, run_next, settings
from automation.tests.test_compatibility_policy import current_version, sync_removed_keys

REPO_ROOT = Path(__file__).resolve().parents[2]
RUN_AGENT = REPO_ROOT / "automation/supervisor/run_agent.sh"
UPGRADING = REPO_ROOT / "docs/workflows/upgrading.md"
RELEASE = settings.REMOVED_ENV_RELEASE
# Pages that told a reader when the old names stop working. Each must now say they were removed.
REMOVAL_PAGES = (
    "CHANGELOG.md",
    "automation/README.md",
    "docs/architecture/enterprise-readiness.md",
    "docs/reference/compatibility.md",
    "docs/reference/troubleshooting.md",
    "docs/workflows/boundroom.md",
    "docs/workflows/upgrading.md",
)
# A promise that the old names still work until a later release: "stop working in", "until",
# "aliases in", or a release that "refuses" or "stops reading" them.
VERSION = r"`?(v\d+\.\d+\.\d+)`?"
PROMISE = re.compile(rf"(?:stops? working in|[Uu]ntil|aliases in) {VERSION}|{VERSION} (?:refuses|stops reading)")
REMOVED = re.compile(rf"[Rr]emoved in {VERSION}")
# A line about the retired names. Another deprecation's release, on a line of its own, isn't checked.
OLD_NAMES = re.compile(r"REPO_AUTOMATION_|OWLORY_|allow_owlory_specific|Owlory|[Oo]ld (?:variable )?names?")
# Every name an operator set before v0.7.0, and its replacement. Pinned here, not derived, so a name
# dropped from the registry by mistake is caught.
OPERATOR_NAMES = {
    **{
        f"REPO_AUTOMATION_{suffix}": f"BOUNDROOM_{suffix}"
        for suffix in (
            "AGENT_RUNNER",
            "CODEX_BIN",
            "CLAUDE_BIN",
            "CLAUDE_PERMISSION_MODE",
            "HERMES_BIN",
            "HERMES_USAGE_DIR",
            "HERMES_TRANSPORT",
            "HERMES_MAX_TURNS",
            "HERMES_SANDBOX_IMAGE",
            "HERMES_PYTHON",
            "SANDBOX_PROBE_COMMAND",
        )
    },
    "OWLORY_CODEX_BIN": "BOUNDROOM_CODEX_BIN",
}
SUPERVISOR_EXPORTS = {
    f"{prefix}_SUPERVISOR_{suffix}": f"BOUNDROOM_SUPERVISOR_{suffix}"
    for prefix in ("REPO_AUTOMATION", "OWLORY")
    for suffix in ("CONTEXT_FILE", "HANDOFF_FILE", "SLICE_ID")
}


def refusal(name: str, replacement: str) -> str:
    return f"{name} was removed in {RELEASE} and is no longer read; set {replacement} instead, or unset {name}."


def warning(name: str, replacement: str) -> str:
    return f"warning: {name} was removed in {RELEASE} and is ignored; {replacement} is set. Unset {name}."


def promises(text: str) -> list[str]:
    return [before or after for line in text.splitlines() if OLD_NAMES.search(line) for before, after in PROMISE.findall(line)]


def removals(text: str) -> list[str]:
    return [found for line in text.splitlines() if OLD_NAMES.search(line) for found in REMOVED.findall(line)]


def unpublished_notes(changelog: str, current: str | None = None) -> str:
    """The changelog's Unreleased section, the current version's and the removal release's.

    Unreleased and the current version are the notes a release still publishes. The removal
    release's section is where the removal is announced, and it keeps that note once later
    releases follow. Other older sections are notes already published, so they keep what they said.
    """
    current = current or "{}.{}.{}".format(*current_version())
    removed = RELEASE.removeprefix("v")
    sections = changelog.split("\n## ")
    return "\n".join(part for part in sections[1:] if part.startswith(("Unreleased", f"{current} ", f"{removed} ")))


def unreleased_notes(changelog: str) -> str:
    """The changelog's Unreleased section alone."""
    return "\n".join(part for part in changelog.split("\n## ")[1:] if part.startswith("Unreleased"))


def empty_queue(directory: str) -> Path:
    example = json.loads((REPO_ROOT / "automation/examples/example-slices.json").read_text(encoding="utf-8"))
    queue = Path(directory) / "slices.json"
    queue.write_text(json.dumps({**example, "slices": []}), encoding="utf-8")
    return queue


class RegistryTests(unittest.TestCase):
    def test_the_registry_lists_every_removed_name_with_its_replacement(self) -> None:
        listed = {name: setting.env for setting in settings.SETTINGS for name in setting.removed_env}
        self.assertEqual({**OPERATOR_NAMES, **SUPERVISOR_EXPORTS}, listed)

    def test_no_setting_reads_a_removed_name(self) -> None:
        for setting in settings.SETTINGS:
            with self.subTest(setting=setting.id):
                self.assertEqual((setting.env,) if setting.env else (), setting.env_names)

    def test_a_removed_name_alone_never_reaches_the_value(self) -> None:
        for name, replacement in OPERATOR_NAMES.items():
            setting = next(s for s in settings.SETTINGS if s.env == replacement)
            with self.subTest(name=name):
                resolution = settings.resolve(setting.id, settings.Sources(environ={name: "from-old-name"}))
                self.assertNotEqual("from-old-name", resolution.value)
                self.assertNotIn(name, [step.name for step in resolution.chain])


class RemovedEnvTests(unittest.TestCase):
    def test_a_removed_name_alone_is_refused_naming_its_replacement(self) -> None:
        for name, replacement in OPERATOR_NAMES.items():
            with self.subTest(name=name):
                self.assertEqual(
                    settings.RemovedEnv(refusals=(refusal(name, replacement),), warnings=()),
                    settings.removed_env({name: "x"}),
                )

    def test_a_removed_name_beside_its_replacement_only_warns(self) -> None:
        for name, replacement in OPERATOR_NAMES.items():
            with self.subTest(name=name):
                self.assertEqual(
                    settings.RemovedEnv(refusals=(), warnings=(warning(name, replacement),)),
                    settings.removed_env({name: "old", replacement: "new"}),
                )

    def test_an_empty_replacement_still_counts_as_set(self) -> None:
        # An empty BOUNDROOM_* name always shadowed the old one, which therefore changed nothing.
        found = settings.removed_env({"REPO_AUTOMATION_CLAUDE_BIN": "old", "BOUNDROOM_CLAUDE_BIN": ""})
        self.assertEqual((), found.refusals)
        self.assertEqual((warning("REPO_AUTOMATION_CLAUDE_BIN", "BOUNDROOM_CLAUDE_BIN"),), found.warnings)

    def test_an_empty_removed_name_changes_nothing_and_says_nothing(self) -> None:
        self.assertEqual(settings.RemovedEnv((), ()), settings.removed_env({"REPO_AUTOMATION_AGENT_RUNNER": ""}))

    def test_the_old_names_the_supervisor_exported_raise_nothing(self) -> None:
        # Only a runner of an old supervisor would have them; the nested-run check handles that.
        self.assertEqual(settings.RemovedEnv((), ()), settings.removed_env({name: "x" for name in SUPERVISOR_EXPORTS}))

    def test_current_names_raise_nothing(self) -> None:
        current = {setting.env: "x" for setting in settings.SETTINGS if setting.env}
        self.assertEqual(settings.RemovedEnv((), ()), settings.removed_env(current))

    def test_findings_come_in_registry_order(self) -> None:
        found = settings.removed_env(
            {"REPO_AUTOMATION_CODEX_BIN": "/new", "OWLORY_CODEX_BIN": "/old", "REPO_AUTOMATION_AGENT_RUNNER": "hermes"}
        )
        self.assertEqual(
            (
                refusal("REPO_AUTOMATION_AGENT_RUNNER", "BOUNDROOM_AGENT_RUNNER"),
                refusal("REPO_AUTOMATION_CODEX_BIN", "BOUNDROOM_CODEX_BIN"),
                refusal("OWLORY_CODEX_BIN", "BOUNDROOM_CODEX_BIN"),
            ),
            found.refusals,
        )


class EntryPointTests(unittest.TestCase):
    def run_entry_point(self, main, environ: dict[str, str]) -> tuple[int, str, str]:
        stderr, stdout = io.StringIO(), io.StringIO()
        with tempfile.TemporaryDirectory() as directory:
            queue = empty_queue(directory)
            with redirect_stderr(stderr), redirect_stdout(stdout):
                code = main(["--dry-run", "--queue", str(queue)], repo_root=Path(directory), environ=environ)
        return code, stdout.getvalue(), stderr.getvalue()

    def test_run_next_and_run_lanes_refuse_a_removed_name_before_they_start(self) -> None:
        for label, main in (("run_next", run_next.main), ("run_lanes", run_lanes.main)):
            with self.subTest(label):
                code, stdout, stderr = self.run_entry_point(main, {"REPO_AUTOMATION_HERMES_BIN": "hermes"})
                self.assertEqual(78, code)
                self.assertEqual("", stdout)
                self.assertEqual([f"stop: {refusal('REPO_AUTOMATION_HERMES_BIN', 'BOUNDROOM_HERMES_BIN')}"], stderr.splitlines())

    def test_run_next_warns_about_a_shadowed_removed_name_and_carries_on(self) -> None:
        environ = {"REPO_AUTOMATION_HERMES_BIN": "old", "BOUNDROOM_HERMES_BIN": "hermes"}
        code, stdout, stderr = self.run_entry_point(run_next.main, environ)
        self.assertEqual(0, code)
        self.assertEqual(warning("REPO_AUTOMATION_HERMES_BIN", "BOUNDROOM_HERMES_BIN"), stderr.splitlines()[0])
        self.assertEqual("stop: no eligible queued slice found.\n", stdout)


class RunAgentTests(unittest.TestCase):
    """run_agent.sh, run on its own, refuses the same names, and no longer exports the old ones."""

    def run_wrapper(self, *args: str, **environ: str) -> subprocess.CompletedProcess[str]:
        """Run the wrapper on a root that isn't a checkout, so anything that gets past the check stops with 66."""
        env = {
            key: value for key, value in os.environ.items() if not key.startswith(("BOUNDROOM_", "REPO_AUTOMATION_", "OWLORY_"))
        }
        env.update(environ)
        argv = args or ("--repo-root", "/nonexistent/boundroom-root", "--sandbox-probe")
        return subprocess.run(["bash", str(RUN_AGENT), *argv], env=env, capture_output=True, text=True, check=False)

    def test_a_removed_name_alone_stops_run_agent_with_exit_78(self) -> None:
        for name, replacement in OPERATOR_NAMES.items():
            with self.subTest(name=name):
                result = self.run_wrapper(**{name: "x"})
                self.assertEqual(78, result.returncode, result.stderr)
                self.assertEqual(refusal(name, replacement), result.stderr.strip())

    def test_a_shadowed_removed_name_only_warns(self) -> None:
        result = self.run_wrapper(REPO_AUTOMATION_AGENT_RUNNER="hermes", BOUNDROOM_AGENT_RUNNER="claude")
        self.assertEqual(66, result.returncode, result.stderr)
        self.assertIn(warning("REPO_AUTOMATION_AGENT_RUNNER", "BOUNDROOM_AGENT_RUNNER"), result.stderr)

    def test_an_empty_replacement_still_counts_as_set(self) -> None:
        result = self.run_wrapper(REPO_AUTOMATION_CLAUDE_BIN="old", BOUNDROOM_CLAUDE_BIN="")
        self.assertEqual(66, result.returncode, result.stderr)
        self.assertIn(warning("REPO_AUTOMATION_CLAUDE_BIN", "BOUNDROOM_CLAUDE_BIN"), result.stderr)

    def test_an_empty_removed_name_changes_nothing_and_says_nothing(self) -> None:
        result = self.run_wrapper(REPO_AUTOMATION_AGENT_RUNNER="")
        self.assertEqual(66, result.returncode, result.stderr)
        self.assertNotIn("removed in", result.stderr)

    def test_help_still_prints_the_usage_with_a_removed_name_set(self) -> None:
        """The usage says what v0.7.0 removed, so an operator who was refused can read it."""
        result = self.run_wrapper("--help", REPO_AUTOMATION_CODEX_BIN="/opt/codex")
        self.assertEqual(0, result.returncode, result.stderr)
        self.assertIn("were removed\nin v0.7.0", result.stderr)

    def test_run_agent_names_the_same_release_and_reads_no_old_name(self) -> None:
        text = RUN_AGENT.read_text(encoding="utf-8")
        self.assertIn(f'removed_release="{RELEASE}"', text)
        self.assertEqual({RELEASE}, set(re.findall(r"v\d+\.\d+\.\d+", text)))
        self.assertNotRegex(text, r"export (REPO_AUTOMATION|OWLORY)_")
        self.assertNotIn("${OWLORY_CODEX_BIN", text)

    def test_the_sync_refuses_the_retired_manifest_key_from_the_same_release(self) -> None:
        self.assertEqual({"allow_owlory_specific": RELEASE}, sync_removed_keys())


class BenchmarkTests(unittest.TestCase):
    """A benchmark run refuses a removed name before any session starts, instead of each session failing."""

    def test_run_and_lanes_stop_with_exit_78_before_any_session(self) -> None:
        from automation.benchmark import run as benchmark_run

        for command in ("run", "lanes"):
            with self.subTest(command=command), tempfile.TemporaryDirectory() as directory:
                stderr = io.StringIO()
                environ = {"PATH": os.environ.get("PATH", ""), "REPO_AUTOMATION_HERMES_TRANSPORT": "stream-json"}
                with unittest.mock.patch.dict(os.environ, environ, clear=True), redirect_stderr(stderr):
                    code = benchmark_run.main([command, "--run-dir", directory, "--instances", "x"])
                self.assertEqual(78, code)
                self.assertEqual(
                    [f"stop: {refusal('REPO_AUTOMATION_HERMES_TRANSPORT', 'BOUNDROOM_HERMES_TRANSPORT')}"],
                    stderr.getvalue().splitlines(),
                )
                self.assertEqual([], list(Path(directory).iterdir()))


class DocsTests(unittest.TestCase):
    def test_the_upgrade_guide_names_each_removed_name_and_its_replacement(self) -> None:
        text = UPGRADING.read_text(encoding="utf-8")
        rows = dict(re.findall(r"^\| `([A-Z0-9_]+)` \| `([A-Z0-9_]+)` \|", text, re.MULTILINE))
        every = {**OPERATOR_NAMES, **SUPERVISOR_EXPORTS}
        self.assertEqual(every, {name: rows.get(name) for name in every})

    def test_each_page_says_the_old_names_were_removed_and_none_promises_they_still_work(self) -> None:
        for page in REMOVAL_PAGES:
            with self.subTest(page=page):
                text = (REPO_ROOT / page).read_text(encoding="utf-8")
                # A published release's notes keep what they said, such as 0.6.0's "until v0.7.0".
                current = unreleased_notes(text) if page == "CHANGELOG.md" else text
                notes = unpublished_notes(text) if page == "CHANGELOG.md" else text
                self.assertEqual([], promises(current), f"{page} still says the old names work until a release")
                self.assertTrue(removals(notes), f"{page} doesn't say when the old names were removed")
                self.assertEqual({RELEASE}, set(removals(notes)))

    def test_only_the_unpublished_changelog_notes_are_checked(self) -> None:
        current = "{}.{}.{}".format(*current_version())
        changelog = (
            "# Changelog\n\n## Unreleased\n\n- a\n\n"
            f"## {current} (2026-01-01)\n\n- b\n\n## 0.0.1 (2025-01-01)\n\n- `OWLORY_CODEX_BIN` stops working in v9.9.0.\n"
        )
        self.assertEqual("Unreleased\n\n- a\n", unreleased_notes(changelog))
        notes = unpublished_notes(changelog)
        self.assertIn("- a", notes)
        self.assertIn("- b", notes)
        self.assertNotIn("v9.9.0", notes)

    def test_the_removal_release_keeps_its_note_after_a_later_release(self) -> None:
        removed = RELEASE.removeprefix("v")
        major, minor, patch = (int(part) for part in removed.split("."))
        later = f"{major}.{minor}.{patch + 1}"
        changelog = (
            f"# Changelog\n\n## Unreleased\n\n## {later} (2026-01-02)\n\n- A fix.\n\n"
            f"## {removed} (2026-01-01)\n\n- The old names were removed in {RELEASE}. `OWLORY_CODEX_BIN` is no longer read.\n"
        )
        notes = unpublished_notes(changelog, current=later)
        self.assertEqual({RELEASE}, set(removals(notes)))
        self.assertNotIn("A fix", unpublished_notes(changelog, current="9.9.9"))

    def test_the_patterns_skip_other_releases_and_other_deprecations(self) -> None:
        self.assertEqual(["v9.9.0"], promises("`OWLORY_CODEX_BIN` stops working in v9.9.0. Releases up to v0.4.0 have none."))
        self.assertEqual(["v9.9.0"], promises("| Old name | Replacement | Until v9.9.0 |"))
        self.assertEqual([], promises("`Tools/repo-automation-sync.sh` stops working in v9.8.0."))
        self.assertEqual(["v9.9.0"], removals("The old names were removed in `v9.9.0`."))
        self.assertEqual([], removals("A flag was removed in v9.9.0."))


if __name__ == "__main__":
    unittest.main()
